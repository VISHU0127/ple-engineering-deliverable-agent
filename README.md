# Engineering Deliverable Agent

An autonomous harness for Google's Physical-Engineering’s Last Exam. It uses the organizer's
WebSocket adapter and a custom tool-calling loop targeting the sponsored Claude Opus 5.5 model.

The worker inspects project inputs and available task apps, computes results in the task container,
writes the requested deliverables, and records checkpoints. When the task budget allows, a fresh
reviewer examines the files against the original task and sends actionable findings into a repair
pass. The worker and reviewer use the same model. Checkpoints verify file presence and nonzero
size. Format and engineering checks depend on the task data, tooling, and model.

The Kaggle notebook embeds this entry and exercises its WebSocket, model adapter, and task tools
using a scripted model. These smoke fixtures exercise all four disciplines and cover review repair,
task-app discovery and invocation, and cancellation. They measure integration behavior.

## Official evaluation

Run from a separate clone of [Google's PLE kit](https://github.com/google-research/ple). The
entry needs its own Git repository. Configure Docker, uv, Harbor 0.20.0 with websockets, access to
the [gated tasks](https://huggingface.co/datasets/google/physical-engineerings-last-exam), and the
model proxy and judge described in the [development evaluation guide](https://github.com/google-research/ple/tree/main/eval).
The local proxy can incur Google Cloud usage charges. Store credential settings outside the entry.

```bash
uv run python -m kit validate /path/to/entry
uv run python -m kit check /path/to/entry --cancel-test --env-file local.env
uv run python eval/run.py /path/to/entry --env-file local.env
uv run python -m kit artifacts /path/to/entry
```

Commit the generated artifacts together with the matching harness revision, then repeat the
readiness check before submitting. See the [competition guide](https://ple-bench.com/competition/guide).

Protocol adapter copied from the official `plan-verify` starter at revision
`5cf736f8b6e6f28eea71cae52de0c3bedaa88fa2` under Apache-2.0.

Kaggle notebook: https://www.kaggle.com/code/beabadoobeedo/ple-engineering-deliverable-agent

Kaggle notebook version 4 passed five scripted integration checks and `kit validate`. The full `kit check` stopped at missing `MODEL_PROXY_URL` and `MODEL_PROXY_KEY`; the Kaggle runtime has no Docker executable. No 29-task dev evaluation or `artifacts/` has been generated.
