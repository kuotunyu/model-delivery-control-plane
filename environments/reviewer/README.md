# Isolated reviewer environment

Use this environment for the offline demo and identity checks on Python 3.12. It installs the review dependencies without installing the root project. The source code still comes from this checkout. The historical root manifest and lock contribute to serving identity hashes and must stay unchanged to replay the published evidence.

From the repository root in a fresh PowerShell session, with UV_PROJECT_ENVIRONMENT unset, run the following commands. The first sync may download packages.

~~~powershell
uv sync --project environments/reviewer --locked --no-build --group ml --python 3.12
uv audit --project environments/reviewer --locked
$env:PYTHONPATH = (Resolve-Path src).Path
uv run --project environments/reviewer --no-sync python scripts/reviewer-demo.py --repository-root .
uv run --project environments/reviewer --no-sync python -m pytest -q tests/contract/workload/test_serving_identity_isolation.py tests/contract/workload/test_wave1_inventory.py
~~~

Expect a passing baseline, two deliberate rejections, and a final MDCP_REVIEWER_DEMO_PASS with three cases. A successful replay checks the original files. It does not establish that the historical models were trained with this environment or clear advisories in the original lock.

For maintenance, update only the reviewer manifest and lock, then rerun the checks above. Do not regenerate any reference digest to accommodate dependency updates.
