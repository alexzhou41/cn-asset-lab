# -*- coding: utf-8 -*-
"""Publish the workspace state to GitHub over api.github.com.

Why not `git push`: on this machine github.com is unreliable (Windows schannel
TLS gets reset; git works only after `http.sslBackend=openssl`), while
api.github.com is stable over OpenSSL. See github_api.py.

What gets published:
  * the refreshed congressional-trading artifacts (snapshot, trades, analysis)
  * the rebuilt mini app payload (data.json) and the rebuilt static site
  * the pipeline source files that produce them, so the repository stays a
    complete, runnable mirror of the workspace

Only files whose content actually changed are included in the commit.

Usage:
  python api_commit.py [--skip <repo/path>]...
"""
import argparse
import hashlib
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import github_api as ga  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
WS = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
REPO = "alexzhou41/cn-asset-lab"
BRANCH = "main"

# Pipeline scripts that must live in the repository for it to be reproducible.
PIPELINE_SCRIPTS = [
    "policy_refresh.py",      # incremental fetch -> merge -> recompute -> rebuild
    "policy_analysis.py",     # snapshot merge + post-trade returns
    "cn_policy_export.py",    # writes mini app data.json payload
    "cn_site_build.py",       # rebuilds the static site
    "us_prices.py",           # Sina US daily closes with local cache
    "collect_policy_trades.py",
    "cn_strategies.py",       # A-share allocation engine
    "github_api.py",          # api.github.com transport
    "api_commit.py",          # this publisher
    "cloud_task_sync.py",     # local mirror sync
    "setup_selfhosted_runner.py",
    "fetch_job_log.py",
    "pages_deploy.py",        # publishes the site to the gh-pages branch
]

# workspace path -> repository path
EXPLICIT = [
    (os.path.join(WS, "carry", "output", "policy_trades_snapshot.csv"),
     "carry/output/policy_trades_snapshot.csv"),
    (os.path.join(WS, "carry", "output", "policy_trades.csv"),
     "carry/output/policy_trades.csv"),
    (os.path.join(WS, "carry", "output", "policy_analysis.json"),
     "carry/output/policy_analysis.json"),
    (os.path.join(WS, "miniapps", "china-all-weather", "miniapp", "client", "data.json"),
     "miniapps/china-all-weather/miniapp/client/data.json"),
    (os.path.join(WS, "miniapps", "china-all-weather", "miniapp", "client", "index.html"),
     "miniapps/china-all-weather/miniapp/client/index.html"),
    (os.path.join(WS, "site_cn_allweather", "index.html"),
     "site_cn_allweather/index.html"),
    (os.path.join(WS, "carry", "requirements.txt"), "requirements.txt"),
    (os.path.join(WS, "github_pages", ".github", "workflows", "update-site.yml"),
     ".github/workflows/update-site.yml"),
    (os.path.join(WS, "github_pages", "repo", "WORKFLOW.yml"), "WORKFLOW.yml"),
    (os.path.join(WS, "github_pages", "repo", ".gitignore"), ".gitignore"),
    (os.path.join(WS, "github_pages", "README.md"), "README.md"),
]


def collect():
    """Return [(repo_path, local_path)] for everything that should be published."""
    items = list(EXPLICIT)
    carry_dir = os.path.join(WS, "carry")
    for name in PIPELINE_SCRIPTS:
        items.append((os.path.join(carry_dir, name), f"carry/{name}"))
    return items


# --------------------------------------------------------------------------
# Cloud-safe variant of the pipeline scripts
#
# 本机（D:\_local_cnassetlab）跑的这几份脚本必须用字面量路径：桌面端的 bash 路径闸
# 会静态解析脚本的写入目标，凡是 os.path.dirname(os.path.abspath(__file__)) 这类
# 算出来的路径一律拒绝（2026-12-28 实测）。
#
# 但仓库里的同一批脚本是由 GitHub 托管 runner（ubuntu-latest）执行的，那里
# D:\ 根本不存在：2026-12-29 把本地这版推到仓库后，云端 workflow 的
# "Publish site to GitHub Pages" 步骤直接报
#   site directory missing: D:\_local_cnassetlab/site_cn_allweather
# 而整条刷新管线（carry/policy_refresh.py 等）同样会崩。
#
# 所以发布到仓库的管线脚本要做一次「去 Windows 化」：把字面量路径换回
# __file__ 相对路径。产物文件（CSV / JSON / index.html）内容不变。
# 键用拼接写法，这样这份源码里不会出现连续的 r"D:\_local_cnassetlab..." 字面量，
# 变换本身不会把下面这张表改坏（发布到仓库的版本仍是一张能用的表）。
_Q = 'r"'
_D = r'D:\_local_cnassetlab'
CLOUD_PATH_MAP = [
    (_Q + _D + r'\carry"',
     'os.path.dirname(os.path.abspath(__file__))'),
    (_Q + _D + r'\figures"',
     'os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "figures")'),
    (_Q + _D + r'\miniapps\china-all-weather\miniapp\client\data.json"',
     'os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "miniapps", '
     '"china-all-weather", "miniapp", "client", "data.json")'),
    (_Q + _D + r'\data\us_stocks"',
     'os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "us_stocks")'),
    (_Q + _D + '"',
     'os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))'),
]


def cloud_variant(text):
    """Replace the local Windows literals with __file__-relative equivalents."""
    for literal, portable in CLOUD_PATH_MAP:
        text = text.replace(literal, portable)
    return text


def resolve_token():
    t = os.environ.get("GITHUB_API_TOKEN") or os.environ.get("GH_TOKEN")
    if t:
        return t.strip()
    gh = r"C:\Program Files\GitHub CLI\gh.exe"
    if os.path.exists(gh):
        r = subprocess.run([gh, "auth", "token"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    raise RuntimeError("no GitHub token available")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip", action="append", default=[],
                    help="repository path to skip (repeatable)")
    ap.add_argument("--delete", action="append", default=[],
                    help="repository path to delete (repeatable)")
    ap.add_argument("--repo", default=REPO)
    ap.add_argument("--branch", default=BRANCH)
    args = ap.parse_args()
    skip = set(args.skip)

    tok = resolve_token()
    remote, _ = ga.list_tree(args.repo, args.branch, tok)
    print(f"remote blobs on {args.branch}: {len(remote)}", flush=True)

    changed, missing = [], []
    for local, repo_path in collect():
        if repo_path in skip:
            print(f"  skipped by request: {repo_path}", flush=True)
            continue
        if repo_path in set(args.delete):
            continue
        if not os.path.exists(local):
            missing.append(repo_path)
            continue
        with open(local, "rb") as f:
            data = f.read()
        if repo_path in {f"carry/{name}" for name in PIPELINE_SCRIPTS}:
            text = data.decode("utf-8")
            text = cloud_variant(text)
            data = text.encode("utf-8")
        local_sha = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        cur = remote.get(repo_path)
        if cur and cur["sha"] == local_sha:
            continue
        changed.append((repo_path, data, cur["sha"] if cur else None))

    for repo_path in missing:
        print(f"  missing locally, skipped: {repo_path}", flush=True)
    if not changed:
        print("nothing changed; no commit", flush=True)
        print("PUBLISH_NOOP")
        return 0

    for repo_path, data, old in changed:
        print(f"  changed: {repo_path} ({len(data)} bytes, old={old})", flush=True)

    payload = {repo_path: data for repo_path, data, _old in changed}
    for repo_path in args.delete:
        payload[repo_path] = None
        print(f"  deleted: {repo_path}", flush=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    res = ga.commit_files(args.repo, payload, f"chore: refresh site and data {stamp}",
                          ref=args.branch, tok=tok)
    print(f"commit {res['commit']} on {args.branch}", flush=True)
    print("PUBLISH_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
