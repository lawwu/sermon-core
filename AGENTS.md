# sermon-core

Shared library behind two church sermon sites. The README covers the interface,
the sermon record schema and its versioning rules.

```bash
uv sync                      # Python 3.11+, no runtime dependencies
uv run pytest
uv run ruff check
uv run ty check
uvx prek run --all-files     # hooks, including actionlint
uvx zizmor .github/          # after changing a workflow; relock with `gh actions-lock`
```

- The package has no runtime dependencies. Keep it that way: transcription lives
  in the `ingest` extra (Apple silicon only) and is imported lazily, and tests
  fake those modules.
- `sc.ingest` and `sc.heal` download from YouTube and run the model for a long
  time. Don't run them to test a change.
- Code only: no transcripts or church metadata, beyond the small `tests/fixtures`.
- The constants in `transcribe.py` were chosen by measurement. Read the comment
  beside one before changing it.
- Changes to `schema/sermon-record.v1.json` must be additive, and
  `sermon_core/record.py` has to match.
- The code isn't auto-formatted, so don't run `ruff format` over it.
