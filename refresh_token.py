import json
import os
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REFRESH_URL = "https://graph.threads.com/refresh_access_token"
TELEGRAM_API_BASE = "https://api.telegram.org"
SECRET_NAME = "THREADS_ACCESS_TOKEN"


def http_request(
    method: str,
    url: str,
    *,
    params: dict | None = None,
    json_body: dict | None = None,
    timeout: int = 25,
) -> tuple[int, str]:
    full_url = f"{url}?{urlencode(params)}" if params else url
    headers = {"User-Agent": "threads-watcher/1.0"}
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = Request(full_url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return exc.code, body


def notify_error(token: str, chat_id: str, message: str) -> None:
    if not token or not chat_id:
        return
    try:
        http_request(
            "POST",
            f"{TELEGRAM_API_BASE}/bot{token}/sendMessage",
            json_body={"chat_id": chat_id, "text": f"⚠️ Threads token refresh failed: {message}"},
            timeout=15,
        )
    except Exception:
        pass


def update_github_secret(repo: str, gh_pat: str, secret_name: str, secret_value: str) -> None:
    """Update a GitHub Actions secret via preinstalled `gh` CLI (token passed over stdin)."""
    env = os.environ.copy()
    env["GH_TOKEN"] = gh_pat
    proc = subprocess.run(
        ["gh", "secret", "set", secret_name, "--repo", repo],
        input=secret_value,
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gh secret set exited {proc.returncode}")


def main() -> int:
    threads_token = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
    gh_pat = os.environ.get("GH_SECRETS_PAT", "").strip()
    github_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    alert_tg_token = os.environ.get("ALERT_TELEGRAM_TOKEN", "").strip()
    alert_tg_chat_id = os.environ.get("ALERT_TELEGRAM_CHAT_ID", "").strip()

    if not threads_token or not gh_pat or not github_repo:
        print(
            "Missing required env vars (THREADS_ACCESS_TOKEN, GH_SECRETS_PAT, GITHUB_REPOSITORY).",
            file=sys.stderr,
        )
        return 1

    # 1. Refresh Threads long-lived token (must be unexpired and >= 24h old)
    try:
        status, body = http_request(
            "GET",
            REFRESH_URL,
            params={
                "grant_type": "th_refresh_token",
                "access_token": threads_token,
            },
            timeout=25,
        )
    except (URLError, TimeoutError, OSError) as exc:
        notify_error(alert_tg_token, alert_tg_chat_id, f"Network error: {exc}")
        print(f"Meta refresh network error: {exc}", file=sys.stderr)
        return 1

    if status != 200:
        err = body[:300]
        notify_error(alert_tg_token, alert_tg_chat_id, f"Meta API HTTP {status}: {err}")
        print(f"Meta refresh error: {err}", file=sys.stderr)
        return 1

    data = json.loads(body)
    new_token = str(data.get("access_token") or "").strip()
    expires_in = data.get("expires_in", "unknown")
    if not new_token:
        notify_error(alert_tg_token, alert_tg_chat_id, "No access_token returned by Meta.")
        print("Meta refresh error: missing access_token in response.", file=sys.stderr)
        return 1

    # 2. Overwrite THREADS_ACCESS_TOKEN repository secret via gh CLI
    try:
        update_github_secret(github_repo, gh_pat, SECRET_NAME, new_token)
    except Exception as exc:
        notify_error(alert_tg_token, alert_tg_chat_id, f"GitHub secret update error: {exc}")
        print(f"GitHub secret update error: {exc}", file=sys.stderr)
        return 1

    days_label = f" (~{int(expires_in) // 86400}d)" if isinstance(expires_in, int) else ""
    print(f"Successfully refreshed {SECRET_NAME} (expires_in={expires_in}s{days_label}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
