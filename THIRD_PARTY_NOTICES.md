# Third-Party Notices

TestRepair Agent's own source code is licensed under the MIT License in
[`LICENSE`](LICENSE). Third-party packages are not vendored into this
repository; they are installed separately and remain under their own licenses.

## Direct dependencies

The following are the direct dependencies declared in
[`requirements.txt`](requirements.txt). License identifiers are taken from the
installed package metadata at the v0.6.0 release check (2026-12-14); the version
actually installed is resolved by pip.

| Package | Declared license |
|---|---|
| fastapi | MIT |
| uvicorn | BSD-3-Clause |
| pydantic | MIT |
| python-dotenv | BSD-3-Clause |
| PyYAML | MIT |
| openai | Apache-2.0 |
| pytest | MIT |
| SQLAlchemy | MIT |
| redis (redis-py) | MIT |
| httpx (development) | BSD-3-Clause |

All direct dependencies use permissive licenses (MIT, BSD-3-Clause, or
Apache-2.0). No GPL, AGPL, LGPL, SSPL, or Commons Clause license marker was
found in the installed dependency set during the release audit.

Transitive dependencies are resolved by pip and remain under their own
licenses. The audit of the installed set found MIT, BSD, Apache-2.0, PSF-2.0,
and MPL-2.0 expressions. MPL-2.0 components (for example `certifi`, `tqdm`, or
`orjson` depending on the resolved set) are not relicensed by this project;
retain their notices when redistributing a built image or environment.

## Repository contents

- `src/`, `tests/`, `scripts/`, `config/`, `demo_project/`, and the benchmark
  fixtures under `evals/` are project-authored code and data.
- The upstream repositories used by the optional real-world evaluation are
  downloaded to the ignored `eval-results/` directory and are not redistributed
  in this repository. Their fixed revisions and licenses are recorded in
  `evals/real_world/sources.lock.json` and `evals/real_world/README.md`.
- Evaluator-only acceptance tests and reference solutions are intentionally
  excluded from the public repository.
- UI screenshots under `docs/assets/` are generated from the project's own demo
  data.

## Redistributing dependencies

If you redistribute a built artifact (for example the Docker image), keep the
license and notice files shipped with the installed third-party packages. The
project Dockerfile copies `LICENSE` and this notice into `/app`. The Apache-2.0
dependency (`openai`) and BSD-3-Clause dependencies (`uvicorn`,
`python-dotenv`, `httpx`) require preserving their copyright and license
notices when redistributed.
