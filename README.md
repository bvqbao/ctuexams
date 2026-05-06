# CTU Exams

Build archived exam PDFs from Moodle multichoice question-bank XML exports.

The generator reads Moodle XML, extracts embedded assets, fills a CTU LaTeX archive template, and optionally compiles the result with `xelatex`.

## Requirements

- Python 3.11 or newer
- `uv`
- TeX Live with `xelatex`

## Quick Start

Run the sanitized demo first:

```powershell
uv run python scripts/moodle_archive.py examples --metadata examples/archive-config.json --compile
```

For a real semester directory, use this layout:

```text
2425HK3/
  COURSECODE-Questions.xml
```

Then validate a small build:

```powershell
uv run python scripts/moodle_archive.py 2425HK3 --limit 3 --compile
```

Build all XML files in the semester directory:

```powershell
uv run python scripts/moodle_archive.py 2425HK3 --metadata archive-config.json --compile
```

Outputs are written under:

```text
build/archive/<semester>/<course>/
  <course>.tex
  <course>.pdf
  assets/
```

## Configuration

Copy `archive-config.example.json` to `archive-config.json` and fill real course metadata. The `courses.<code>.course` field controls the `Học phần: \myCourse` line, and `instructor` controls the signature name.

If a numerical field is unknown, leave a placeholder. The script does not guess exam scores or time limits. Use `"question_score": "auto"` only after setting a real numeric `max_score`.

Tune image caps globally with `rendering.question_image_width`, `rendering.question_image_height`, `rendering.answer_image_width`, and `rendering.answer_image_height`, or per run with the matching CLI flags.

## Publishing Safety

Do not publish real Moodle exports, generated PDFs, or local exam metadata. The repository `.gitignore` excludes semester directories such as `2425HK3/`, `2526HK2/`, `build/`, and `archive-config.json` by default.

## License

This project is released under the MIT License. See `LICENSE`.
