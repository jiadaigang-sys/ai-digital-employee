"""企业制度全格式文档解析与层级感知切块（完整版：支持 .docx / .pdf / .md）。"""

import re
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf
from docx import Document
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table
from docx.text.paragraph import Paragraph

ALLOWED_EXTENSIONS = {"pdf", "docx", "md"}


@dataclass
class Chunk:
    """单个标准化知识切块（对应 MySQL t_document_chunk 与 Milvus）。"""

    doc_id: str
    chunk_index: int
    title_path: str
    chunk_text: str
    token_count: int
    permission_level: str = "internal"
    source_file: str = ""

    @property
    def chunk_id(self) -> str:
        return f"doc:{self.doc_id}:c:{self.chunk_index + 1:03d}"


@dataclass
class Section:
    level: int
    title: str
    paragraphs: list[str] = field(default_factory=list)
    children: list["Section"] = field(default_factory=list)


class DocumentParser:
    MAX_CHUNK_TOKENS = 512
    MIN_CHUNK_TOKENS = 50
    OVERLAP_CHARS = 64

    def parse(self, file_path: str) -> list[Section]:
        raise NotImplementedError

    def _count_tokens(self, text: str) -> int:
        chinese_chars = len(re.findall(r"[\u4e00-\u9fff]", text))
        other_chars = len(text) - chinese_chars
        return int(chinese_chars * 1.5 + other_chars * 0.75)

    def _flatten_sections(
        self, sections: list[Section], parent_path: str = ""
    ) -> list[dict[str, str]]:
        result: list[dict[str, str]] = []
        for sec in sections:
            current_path = f"{parent_path} > {sec.title}" if parent_path else sec.title
            if sec.paragraphs:
                result.append({"title_path": current_path, "text": "\n".join(sec.paragraphs)})
            result.extend(self._flatten_sections(sec.children, current_path))
        return result

    def chunk_sections(
        self,
        sections: list[Section],
        doc_id: str,
        permission_level: str = "internal",
        source_file: str = "",
    ) -> list[Chunk]:
        chunks: list[Chunk] = []
        chunk_index = 0

        for sec in self._flatten_sections(sections):
            title_path = sec["title_path"]
            text = sec["text"]
            prefix = f"【制度归属: {title_path}】\n"
            body_budget = max(120, self.MAX_CHUNK_TOKENS - self._count_tokens(prefix))
            sub_texts = self._split_by_token_limit(text, body_budget)

            for sub_text in sub_texts:
                full_text = prefix + sub_text
                token_count = self._count_tokens(full_text)
                chunks.append(
                    Chunk(
                        doc_id=doc_id,
                        chunk_index=chunk_index,
                        title_path=title_path,
                        chunk_text=full_text,
                        token_count=token_count,
                        permission_level=permission_level,
                        source_file=source_file,
                    )
                )
                chunk_index += 1

        return self._merge_short_chunks(chunks)

    def _split_by_token_limit(self, text: str, max_tokens: int) -> list[str]:
        if self._count_tokens(text) <= max_tokens:
            return [text]

        sentences = re.split(r"([。；;！？\n])", text)
        parts: list[str] = []
        for i in range(0, len(sentences), 2):
            seg = sentences[i]
            if i + 1 < len(sentences):
                seg += sentences[i + 1]
            if seg:
                parts.append(seg)

        result: list[str] = []
        current = ""
        for seg in parts:
            if self._count_tokens(current + seg) > max_tokens and current:
                result.append(current.strip())
                overlap = current.strip()[-self.OVERLAP_CHARS :]
                current = (
                    overlap + seg
                    if self._count_tokens(overlap + seg) <= max_tokens
                    else seg
                )
            else:
                current += seg
        if current.strip():
            result.append(current.strip())
        return result

    def _merge_short_chunks(self, chunks: list[Chunk]) -> list[Chunk]:
        if not chunks:
            return chunks
        merged: list[Chunk] = [chunks[0]]
        for chunk in chunks[1:]:
            last = merged[-1]
            body = chunk.chunk_text.replace(f"【制度归属: {chunk.title_path}】\n", "", 1)
            combined_text = last.chunk_text + "\n" + body
            if (
                last.title_path == chunk.title_path
                and last.token_count < self.MIN_CHUNK_TOKENS
                and self._count_tokens(combined_text) <= self.MAX_CHUNK_TOKENS
            ):
                last.chunk_text = combined_text
                last.token_count = self._count_tokens(combined_text)
            else:
                merged.append(chunk)

        for idx, c in enumerate(merged):
            c.chunk_index = idx
        return merged

    def _append_to_tree(self, sections: list[Section], new_sec: Section) -> None:
        stack = sections
        parent: Section | None = None
        while stack:
            last = stack[-1]
            if last.level < new_sec.level:
                parent = last
                stack = last.children
            else:
                break
        if parent is not None:
            parent.children.append(new_sec)
        else:
            sections.append(new_sec)


class DocxParser(DocumentParser):
    """Word (.docx) 解析器：按文档原始顺序同时解析 Heading、正文段落与表格。"""

    def parse(self, file_path: str) -> list[Section]:
        doc = Document(file_path)
        sections: list[Section] = []
        current_section: Section | None = None

        for child in doc.element.body.iterchildren():
            if isinstance(child, CT_P):
                para = Paragraph(child, doc)
                text = para.text.strip()
                if not text or text.startswith("图："):
                    continue
                style_name = para.style.name if para.style else ""
                heading_match = re.match(r"Heading\s+(\d+)", style_name, re.IGNORECASE)
                if heading_match:
                    level = min(int(heading_match.group(1)), 3)
                    new_sec = Section(level=level, title=text)
                    self._append_to_tree(sections, new_sec)
                    current_section = new_sec
                else:
                    if current_section is None:
                        current_section = Section(level=1, title=Path(file_path).stem)
                        sections.append(current_section)
                    current_section.paragraphs.append(text)
            elif isinstance(child, CT_Tbl):
                table = Table(child, doc)
                table_lines = self._format_table(table)
                if table_lines:
                    if current_section is None:
                        current_section = Section(level=1, title=Path(file_path).stem)
                        sections.append(current_section)
                    current_section.paragraphs.append("\n".join(table_lines))
        return sections

    @staticmethod
    def _format_table(table: Table) -> list[str]:
        lines: list[str] = []
        for row in table.rows:
            cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            if any(cells):
                lines.append("| " + " | ".join(cells) + " |")
        return lines


class MarkdownParser(DocumentParser):
    """Markdown (.md) 解析器：按 # / ## / ### 构建三层章节树。"""

    def parse(self, file_path: str) -> list[Section]:
        sections: list[Section] = []
        current_section: Section | None = None

        with open(file_path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line:
                    continue
                m = re.match(r"^(#{1,3})\s+(.*)", line)
                if m:
                    level = len(m.group(1))
                    new_sec = Section(level=level, title=m.group(2).strip())
                    self._append_to_tree(sections, new_sec)
                    current_section = new_sec
                else:
                    if current_section is None:
                        current_section = Section(level=1, title=Path(file_path).stem)
                        sections.append(current_section)
                    current_section.paragraphs.append(line)
        return sections


class PdfParser(DocumentParser):
    """PDF (.pdf) 解析器：基于 PyMuPDF 字号启发式 + 章节正则（第X章 / X.X）双重识别标题。"""

    def parse(self, file_path: str) -> list[Section]:
        sections: list[Section] = []
        current_section: Section | None = None

        doc = pymupdf.open(file_path)
        try:
            for page in doc:
                blocks = page.get_text("dict").get("blocks", [])
                for b in blocks:
                    if b.get("type") != 0:
                        continue
                    for line in b.get("lines", []):
                        spans = line.get("spans", [])
                        text = "".join(s.get("text", "") for s in spans).strip()
                        if not text:
                            continue
                        max_font = max((float(s.get("size", 11.0)) for s in spans), default=11.0)
                        level = self._detect_heading_level(text, max_font)
                        if level is not None:
                            new_sec = Section(level=level, title=text)
                            self._append_to_tree(sections, new_sec)
                            current_section = new_sec
                        else:
                            if current_section is None:
                                current_section = Section(level=1, title=Path(file_path).stem)
                                sections.append(current_section)
                            current_section.paragraphs.append(text)
        finally:
            doc.close()
        return sections

    @staticmethod
    def _detect_heading_level(text: str, font_size: float) -> int | None:
        if len(text) > 60:
            return None
        if font_size >= 16.0 or re.match(r"^第[一二三四五六七八九十\d]+章", text):
            return 1
        if font_size >= 13.5 or re.match(r"^(\d+\.\d+\s+|第[一二三四五六七八九十\d]+节)", text):
            return 2
        return None


def parse_and_chunk_file(
    file_path: str,
    doc_id: str,
    permission_level: str = "internal",
) -> list[Chunk]:
    """统一解析入口：仅允许 pdf / docx / md，非法后缀抛出 ValueError。"""
    ext = Path(file_path).suffix.lower().lstrip(".")
    if ext == "docx":
        parser: DocumentParser = DocxParser()
    elif ext == "md":
        parser = MarkdownParser()
    elif ext == "pdf":
        parser = PdfParser()
    else:
        raise ValueError(f"Unsupported file type: {ext}. Only pdf/docx/md allowed")

    sections = parser.parse(file_path)
    return parser.chunk_sections(
        sections=sections,
        doc_id=doc_id,
        permission_level=permission_level,
        source_file=Path(file_path).name,
    )