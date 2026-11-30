# 文件解析的统一入口。索引服务通过 split_file 把原件交给与其格式匹配的解析器。
from pathlib import Path

from langchain_core.documents import Document

from .document_splitter import split_docx
from .pdf_splitter import split_pdf
from .text_splitter import split_markdown, split_txt


# 返回正文和引用定位所需的分块元数据。document_name 可保留原始展示名，避免用暂存文件名作为标题。
def split_file(
    file_path: str | Path,
    *,
    document_name: str | None = None,
) -> list[Document]:
    path = Path(file_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"文件不存在：{file_path}")

    if path.suffix.lower() == ".docx":
        return split_docx(
            path,
            document_name=document_name,
        )

    if path.suffix.lower() == ".pdf":
        return split_pdf(
            path,
            document_name=document_name,
        )

    if path.suffix.lower() in {".txt", ".md"}:
        split = split_markdown if path.suffix.lower() == ".md" else split_txt
        return split(path, document_name=document_name)

    raise ValueError(f"暂不支持该文件类型：{path.suffix.lower()}")
