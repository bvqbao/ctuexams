from __future__ import annotations

import argparse
import base64
import json
import re
import shutil
import string
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, getcontext
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit


TEMPLATE_MARKERS = {
    "header": "%% \\exinput{header}",
    "exercises": "%% \\exinput{exercises}",
    "questionnaire": "%% \\exinput{questionnaire}",
}

LATEX_ESCAPES = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
    "<": r"\textless{}",
    ">": r"\textgreater{}",
}


@dataclass
class Answer:
    text: str
    fraction: Decimal


@dataclass
class Question:
    name: str
    text: str
    answers: list[Answer]
    correct_index: int


@dataclass
class BuildResult:
    xml_path: Path
    tex_path: Path
    pdf_path: Path
    question_count: int
    warnings: list[str]


class MoodleFormatError(ValueError):
    pass


def latex_escape(value: str) -> str:
    return "".join(LATEX_ESCAPES.get(char, char) for char in value)


def safe_filename(value: str) -> str:
    decoded = unquote(value)
    decoded = decoded.replace("\\", "/").rsplit("/", 1)[-1]
    decoded = re.sub(r"[^A-Za-z0-9._-]+", "_", decoded)
    decoded = decoded.strip("._")
    return decoded or "asset"


def safe_stem(value: str) -> str:
    stem = Path(safe_filename(value)).stem
    return stem or "exam"


def normalize_plugin_path(value: str) -> str:
    split = urlsplit(value)
    path = unquote(split.path)
    path = path.replace("\\", "/")
    path = path.replace("@@PLUGINFILE@@/", "")
    path = path.replace("@@PLUGINFILE@@", "")
    return path.lstrip("/")


class MoodleHtmlToLatex(HTMLParser):
    def __init__(self, image_map: dict[str, str], image_options: str) -> None:
        super().__init__(convert_charrefs=True)
        self.image_map = image_map
        self.image_options = image_options
        self.out: list[str] = []
        self.in_pre = False
        self.skip_depth = 0
        self.inline_stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {key.lower(): value or "" for key, value in attrs}

        if tag in {"script", "style"}:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag in {"p", "div", "section"}:
            self._newline(2)
        elif tag == "br":
            self._newline(1)
        elif tag in {"strong", "b"}:
            self.out.append(r"\textbf{")
            self.inline_stack.append("}")
        elif tag in {"em", "i"}:
            self.out.append(r"\emph{")
            self.inline_stack.append("}")
        elif tag == "code":
            self.out.append(r"\texttt{")
            self.inline_stack.append("}")
        elif tag == "pre":
            self._newline(2)
            self.out.append(r"\begin{Verbatim}[fontsize=\small]" + "\n")
            self.in_pre = True
        elif tag == "img":
            self._append_image(attr_map.get("src", ""))
        elif tag == "ul":
            self._newline(2)
            self.out.append(r"\begin{itemize}" + "\n")
        elif tag == "ol":
            self._newline(2)
            self.out.append(r"\begin{enumerate}" + "\n")
        elif tag == "li":
            self._newline(1)
            self.out.append(r"\item ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            if self.skip_depth:
                self.skip_depth -= 1
            return
        if self.skip_depth:
            return
        if tag in {"p", "div", "section"}:
            self._newline(2)
        elif tag in {"strong", "b", "em", "i", "code"}:
            if self.inline_stack:
                self.out.append(self.inline_stack.pop())
        elif tag == "pre":
            if not self.out or not self.out[-1].endswith("\n"):
                self.out.append("\n")
            self.out.append(r"\end{Verbatim}")
            self._newline(2)
            self.in_pre = False
        elif tag == "ul":
            self._newline(1)
            self.out.append(r"\end{itemize}")
            self._newline(2)
        elif tag == "ol":
            self._newline(1)
            self.out.append(r"\end{enumerate}")
            self._newline(2)

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        if self.in_pre:
            self.out.append(data.replace("\r\n", "\n"))
            return
        text = data.replace("\xa0", " ")
        text = re.sub(r"\s+", " ", text)
        if not text.strip():
            if self.out and not self.out[-1].endswith((" ", "\n", "{")):
                self.out.append(" ")
            return
        self.out.append(latex_escape(text))

    def text(self) -> str:
        while self.inline_stack:
            self.out.append(self.inline_stack.pop())
        text = "".join(self.out)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n[ \t]+", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    def _append_image(self, src: str) -> None:
        rel_path = resolve_image_reference(src, self.image_map)
        self._newline(2)
        if rel_path:
            self.out.append(
                "\\begin{center}\n"
                f"\\includegraphics[{self.image_options}]{{{rel_path}}}\n"
                "\\end{center}"
            )
        else:
            self.out.append(r"\textbf{" + latex_escape(f"[missing image: {src}]") + "}")
        self._newline(2)

    def _newline(self, count: int) -> None:
        current = "".join(self.out)
        existing = len(current) - len(current.rstrip("\n"))
        if existing < count:
            self.out.append("\n" * (count - existing))


def resolve_image_reference(src: str, image_map: dict[str, str]) -> str | None:
    normalized = normalize_plugin_path(src)
    candidates = [
        normalized,
        normalized.rsplit("/", 1)[-1],
        safe_filename(normalized),
        safe_filename(normalized.rsplit("/", 1)[-1]),
    ]
    for candidate in candidates:
        if candidate in image_map:
            return image_map[candidate]
    return None


def html_to_latex(html: str, image_map: dict[str, str], image_options: str) -> str:
    parser = MoodleHtmlToLatex(image_map, image_options)
    parser.feed(html or "")
    parser.close()
    return parser.text()


def extract_files(container: ET.Element | None, asset_dir: Path, prefix: str) -> dict[str, str]:
    if container is None:
        return {}

    image_map: dict[str, str] = {}
    for index, file_node in enumerate(container.findall("file"), 1):
        name = file_node.get("name") or f"file-{index}"
        safe_name = safe_filename(name)
        out_name = f"{prefix}_{index:02d}_{safe_name}"
        out_path = asset_dir / out_name
        encoded = "".join((file_node.text or "").split())
        if not encoded:
            continue
        out_path.write_bytes(base64.b64decode(encoded))

        raw_path = (file_node.get("path") or "/").strip("/")
        key = f"{raw_path}/{name}" if raw_path else name
        rel_path = Path("assets", out_name).as_posix()
        for candidate in {
            normalize_plugin_path(key),
            normalize_plugin_path(name),
            name,
            safe_name,
        }:
            image_map.setdefault(candidate, rel_path)
    return image_map


def parse_fraction(value: str | None) -> Decimal:
    try:
        return Decimal(value or "0")
    except InvalidOperation as exc:
        raise MoodleFormatError(f"Invalid answer fraction: {value!r}") from exc


def parse_moodle_xml(
    xml_path: Path,
    asset_dir: Path,
    limit: int | None,
    question_image_options: str,
    answer_image_options: str,
) -> tuple[list[Question], list[str]]:
    root = ET.parse(xml_path).getroot()
    question_nodes = [node for node in root.findall("question") if node.get("type") == "multichoice"]
    if limit is not None:
        question_nodes = question_nodes[:limit]

    questions: list[Question] = []
    warnings: list[str] = []
    for question_index, node in enumerate(question_nodes, 1):
        name = node.findtext("name/text") or f"Question {question_index}"
        question_text_node = node.find("questiontext")
        image_map = extract_files(question_text_node, asset_dir, f"q{question_index:03d}_question")
        question_html = question_text_node.findtext("text") if question_text_node is not None else ""
        question_latex = html_to_latex(question_html or "", image_map, question_image_options)
        if not question_latex:
            question_latex = latex_escape(name)
            warnings.append(f"{xml_path.name}: question {question_index} has empty text; used its name.")

        answers: list[Answer] = []
        correct_indices: list[int] = []
        for answer_index, answer_node in enumerate(node.findall("answer"), 1):
            answer_image_map = extract_files(
                answer_node,
                asset_dir,
                f"q{question_index:03d}_a{answer_index:02d}",
            )
            answer_html = answer_node.findtext("text") or ""
            answer_latex = html_to_latex(answer_html, answer_image_map, answer_image_options)
            fraction = parse_fraction(answer_node.get("fraction"))
            if fraction > 0:
                correct_indices.append(answer_index - 1)
            answers.append(Answer(text=answer_latex, fraction=fraction))

        if len(answers) != 4:
            raise MoodleFormatError(
                f"{xml_path}: question {question_index} has {len(answers)} answers, expected 4."
            )
        if len(correct_indices) != 1:
            raise MoodleFormatError(
                f"{xml_path}: question {question_index} has {len(correct_indices)} correct answers, expected 1."
            )
        questions.append(
            Question(
                name=name,
                text=question_latex,
                answers=answers,
                correct_index=correct_indices[0],
            )
        )
    return questions, warnings


def render_questions(questions: list[Question]) -> str:
    blocks: list[str] = []
    for question in questions:
        answers = "\n".join(f"  \\item {answer.text}" for answer in question.answers)
        blocks.append(
            "\\begin{question}\n"
            f"{question.text}\n\n"
            "\\begin{answerlist}\n"
            f"{answers}\n"
            "\\end{answerlist}\n"
            "\\end{question}"
        )
    return "\n\n".join(blocks)


def render_answer_key(questions: list[Question]) -> str:
    if not questions:
        return latex_escape("No questions were parsed.")

    rows = ["\\begin{enumerate}", r"\setlength{\itemsep}{0.2ex}"]
    for question in questions:
        choices = []
        for answer_index in range(len(question.answers)):
            label = string.ascii_lowercase[answer_index]
            mark = "x" if answer_index == question.correct_index else " "
            choices.append(f"({label}) \\texttt{{[{mark}]}}")
        row = r"\quad ".join(choices)
        rows.append(f"  \\item {row}")
    rows.append("\\end{enumerate}")
    return "\n".join(rows)


def infer_semester_parts(path: Path) -> tuple[str | None, str | None]:
    match = re.fullmatch(r"(\d{2})(\d{2})HK([123])", path.name, flags=re.IGNORECASE)
    if not match:
        return None, None
    start, end, semester = match.groups()
    return semester, f"20{start}-20{end}"


def infer_course_code(xml_path: Path) -> str:
    stem = xml_path.stem
    stem = re.sub(r"[-_ ]*Questions?$", "", stem, flags=re.IGNORECASE)
    return stem or xml_path.stem


def load_metadata_config(path: Path | None) -> dict[str, Any]:
    if path is None:
        default_path = Path("archive-config.json")
        if not default_path.exists():
            return {}
        path = default_path
    if not path.exists():
        raise FileNotFoundError(path)
    return json.loads(path.read_text(encoding="utf-8"))


def pick_course_config(config: dict[str, Any], course_code: str, xml_path: Path) -> dict[str, Any]:
    courses = config.get("courses", {})
    if not isinstance(courses, dict):
        return {}
    for key in (course_code, xml_path.stem, xml_path.name):
        value = courses.get(key)
        if isinstance(value, dict):
            return value
    return {}


def merged_metadata(
    xml_path: Path,
    question_count: int,
    args: argparse.Namespace,
    config: dict[str, Any],
) -> dict[str, str]:
    course_code = infer_course_code(xml_path)
    semester, year = infer_semester_parts(xml_path.parent)

    raw: dict[str, Any] = {}
    defaults = config.get("defaults", {})
    if isinstance(defaults, dict):
        raw.update(defaults)
    raw.update(pick_course_config(config, course_code, xml_path))

    cli_values = {
        "id": args.exam_id,
        "date": args.date,
        "semester": args.semester,
        "year": args.year,
        "course": args.course,
        "classes": args.classes,
        "time": args.time,
        "max_score": args.max_score,
        "question_score": args.question_score,
        "open_book": args.open_book,
        "instructor": args.instructor,
    }
    raw.update({key: value for key, value in cli_values.items() if value is not None})

    raw.setdefault("id", "...")
    raw.setdefault("semester", semester or "...")
    raw.setdefault("year", year or "...")
    raw.setdefault("course", course_code)
    raw.setdefault("classes", "...")
    raw.setdefault("time", "...")
    raw.setdefault("max_score", "...")
    raw.setdefault("question_score", "...")
    raw.setdefault("open_book", "UNKNOWN")
    raw.setdefault("instructor", "Instructor Name")

    if str(raw.get("question_score", "")).lower() == "auto":
        raw["question_score"] = compute_question_score(str(raw.get("max_score", "")), question_count)

    return {key: str(value) for key, value in raw.items()}


def compute_question_score(max_score: str, question_count: int) -> str:
    getcontext().prec = 12
    try:
        score = Decimal(max_score) / Decimal(question_count)
    except (InvalidOperation, ZeroDivisionError) as exc:
        raise MoodleFormatError(
            "question_score=auto requires a numeric max_score and at least one question."
        ) from exc
    quantized = score.quantize(Decimal("0.0001")).normalize()
    return format(quantized, "f")


def render_header(metadata: dict[str, str]) -> str:
    mapping = {
        "id": "ID",
        "date": "Date",
        "semester": "Semester",
        "year": "Year",
        "course": "Course",
        "classes": "Classes",
        "time": "Time",
        "max_score": "MaxScore",
        "question_score": "QuestionScore",
        "open_book": "OpenBook",
        "instructor": "Instructor",
    }
    lines = ["%% Generated by ctu-exams. Edit metadata in archive-config.json or CLI flags."]
    for key, macro in mapping.items():
        value = metadata.get(key)
        if value is not None:
            lines.append(f"\\{macro}{{{latex_escape(value)}}}")
    return "\n".join(lines)


def render_tex(template_path: Path, metadata: dict[str, str], questions: list[Question]) -> str:
    template = template_path.read_text(encoding="utf-8")
    replacements = {
        TEMPLATE_MARKERS["header"]: render_header(metadata),
        TEMPLATE_MARKERS["exercises"]: render_questions(questions),
        TEMPLATE_MARKERS["questionnaire"]: render_answer_key(questions),
    }
    for marker, replacement in replacements.items():
        if marker not in template:
            raise MoodleFormatError(f"Template marker not found: {marker}")
        template = template.replace(marker, replacement)
    return template


def render_setting(args: argparse.Namespace, config: dict[str, Any], key: str, default: str) -> str:
    cli_value = getattr(args, key)
    if cli_value is not None:
        return str(cli_value)
    rendering = config.get("rendering", {})
    if isinstance(rendering, dict) and key in rendering:
        return str(rendering[key])
    return default


def image_options(width: str, height: str) -> str:
    return f"max width={width},max height={height},keepaspectratio"


def compile_latex(tex_path: Path, engine: str) -> Path:
    if shutil.which(engine) is None:
        raise FileNotFoundError(f"LaTeX engine not found on PATH: {engine}")
    command = [
        engine,
        "-interaction=nonstopmode",
        "-halt-on-error",
        tex_path.name,
    ]
    for _ in range(2):
        completed = subprocess.run(
            command,
            cwd=tex_path.parent,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        if completed.returncode != 0:
            log_path = tex_path.with_suffix(".log")
            raise RuntimeError(
                f"LaTeX failed for {tex_path}. See {log_path}.\n\n{completed.stdout[-4000:]}"
            )
    return tex_path.with_suffix(".pdf")


def build_one(
    xml_path: Path,
    template_path: Path,
    out_root: Path,
    args: argparse.Namespace,
    config: dict[str, Any],
) -> BuildResult:
    course_code = infer_course_code(xml_path)
    semester_dir = xml_path.parent.name if xml_path.parent != Path(".") else "semester"
    out_dir = out_root / semester_dir / safe_stem(course_code)
    asset_dir = out_dir / "assets"
    asset_dir.mkdir(parents=True, exist_ok=True)

    questions, warnings = parse_moodle_xml(
        xml_path,
        asset_dir,
        args.limit,
        image_options(
            render_setting(args, config, "question_image_width", r"0.65\linewidth"),
            render_setting(args, config, "question_image_height", r"0.32\textheight"),
        ),
        image_options(
            render_setting(args, config, "answer_image_width", r"0.52\linewidth"),
            render_setting(args, config, "answer_image_height", r"0.24\textheight"),
        ),
    )
    metadata = merged_metadata(xml_path, len(questions), args, config)
    tex = render_tex(template_path, metadata, questions)

    tex_path = out_dir / f"{safe_stem(course_code)}.tex"
    tex_path.write_text(tex, encoding="utf-8", newline="\n")

    pdf_path = tex_path.with_suffix(".pdf")
    if args.compile:
        pdf_path = compile_latex(tex_path, args.latex_engine)

    return BuildResult(
        xml_path=xml_path,
        tex_path=tex_path,
        pdf_path=pdf_path,
        question_count=len(questions),
        warnings=warnings,
    )


def discover_xml_inputs(input_path: Path) -> list[Path]:
    if input_path.is_file():
        return [input_path]
    if input_path.is_dir():
        return sorted(input_path.glob("*.xml"))
    raise FileNotFoundError(input_path)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build CTU archive exam PDFs from Moodle multichoice XML exports."
    )
    parser.add_argument("input", type=Path, help="A Moodle XML file or a semester directory containing XML files.")
    parser.add_argument("--template", type=Path, default=Path("ctu-archive-template.tex"))
    parser.add_argument("--out-dir", type=Path, default=Path("build/archive"))
    parser.add_argument("--metadata", type=Path, help="JSON metadata file. Defaults to archive-config.json if present.")
    parser.add_argument("--compile", action="store_true", help="Run xelatex after writing the TeX file.")
    parser.add_argument("--latex-engine", default="xelatex")
    parser.add_argument("--limit", type=int, help="Render only the first N questions for a small validation run.")
    parser.add_argument("--question-image-width", help=r"LaTeX width for images inside question text.")
    parser.add_argument("--answer-image-width", help=r"LaTeX width for images inside answer choices.")
    parser.add_argument("--question-image-height", help=r"LaTeX height cap for images inside question text.")
    parser.add_argument("--answer-image-height", help=r"LaTeX height cap for images inside answer choices.")

    parser.add_argument("--exam-id")
    parser.add_argument("--date")
    parser.add_argument("--semester")
    parser.add_argument("--year")
    parser.add_argument("--course")
    parser.add_argument("--classes")
    parser.add_argument("--time")
    parser.add_argument("--max-score")
    parser.add_argument("--question-score", help="Use a value such as 0.2, or 'auto' with --max-score.")
    parser.add_argument("--open-book", choices=["TRUE", "FALSE", "UNKNOWN"])
    parser.add_argument("--instructor")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        xml_inputs = discover_xml_inputs(args.input)
        if not xml_inputs:
            raise FileNotFoundError(f"No XML files found in {args.input}")
        config = load_metadata_config(args.metadata)
        results = [
            build_one(xml_path, args.template, args.out_dir, args, config)
            for xml_path in xml_inputs
        ]
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for result in results:
        print(f"{result.xml_path} -> {result.tex_path} ({result.question_count} questions)")
        if args.compile:
            print(f"{result.xml_path} -> {result.pdf_path}")
        for warning in result.warnings:
            print(f"warning: {warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
