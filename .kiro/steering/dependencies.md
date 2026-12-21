# Project Dependencies Standards

- Use `uv` for project management, dependencies, venv management, project and tests running.
- Use `ruff` for linting.
- Targeting Python>=3.15 (latest in 3.15).
- Dependencies are not locked (no full freeze): the environment follows current releases, and `uv lock --upgrade` stays within current majors. A NEW major of a direct dependency is a reviewed decision — a compatibility review, not a bit-exactness one: pyqenc consumes the dependency's result (scenedetect's content score), the layers below it own their pixels. Transitive dependencies resolve as their parents define them; they are not reviewed.
- `uv tool install` resolves the installed tool's environment on its own — `[tool.uv]` constraints of this project never reach the installed tool.
- External programs dependencies: `ffmpeg` and `mkvtoolnix`. Addition of any other external programs as dependencies must be explicitly approved.
- Approved packages (besides Python base packages): `pandas`, `alive-progress`, `tqdm`, `psutil`, `streamlit`, `pydantic`, `fastapi`, `matplotlib`, `pyyaml`, `scenedetect-headless`. Addition of any other package dependencies must be explicitly approved.
- If extra tools are wanted (even just locally, outside the project dependencies) — ask the user.
