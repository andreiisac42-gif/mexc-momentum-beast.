"""Download and condense logs from a failed GitHub Actions run."""
from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path
from urllib.request import Request, urlopen


def main() -> int:
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    run_id = os.environ.get("SOURCE_WORKFLOW_RUN_ID", "").strip()
    token = os.environ.get("GH_READ_TOKEN", "").strip()
    if not repository or not run_id.isdigit() or not token:
        raise SystemExit("Missing read-only workflow log retrieval context")
    url = f"https://api.github.com/repos/{repository}/actions/runs/{run_id}/logs"
    request = Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    with urlopen(request, timeout=45) as response:
        archive = response.read(20_000_001)
    if len(archive) > 20_000_000:
        raise SystemExit("Workflow log archive exceeds 20 MB")
    chunks = []
    with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
        for name in zipped.namelist():
            if name.endswith(".txt") and not name.startswith("/") and ".." not in Path(name).parts:
                chunks.append(zipped.read(name).decode("utf-8", errors="replace"))
    if not chunks:
        raise SystemExit("No text logs were found in the failed workflow archive")
    output = Path("reports/test_failures.txt")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n\n".join(chunks)[-20000:], encoding="utf-8")
    print(f"Collected bounded diagnostics from failed workflow run {run_id}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
