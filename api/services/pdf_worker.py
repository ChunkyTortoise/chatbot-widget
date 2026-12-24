"""Prints the text of the PDF on stdin. Run by pdf_text.py in its own process.

    python -I pdf_worker.py MAX_PAGES MAX_CHARACTERS MAX_SECONDS MAX_MEMORY_BYTES

It imports nothing from the API, so it starts without the API's settings.
"""

import sys

TOO_LARGE = 3  # exit code


def main() -> int:
    max_pages, max_characters, max_seconds, max_memory = map(int, sys.argv[1:])
    try:
        import resource

        # The process also ends by itself if the API is gone and cannot stop it.
        resource.setrlimit(resource.RLIMIT_CPU, (max_seconds, max_seconds))
        resource.setrlimit(resource.RLIMIT_AS, (max_memory, max_memory))
    except (ImportError, ValueError, OSError):
        pass  # Windows has no such limits; macOS refuses the second

    import fitz  # PyMuPDF

    fitz.TOOLS.mupdf_display_errors(False)
    doc = fitz.open(stream=sys.stdin.buffer.read(), filetype="pdf")
    if doc.page_count > max_pages:
        return TOO_LARGE
    pages = []
    characters = 0
    for page in doc:
        pages.append(page.get_text())
        characters += len(pages[-1])
        if characters > max_characters:
            return TOO_LARGE
    sys.stdout.buffer.write("\n\n".join(pages).encode("utf-8", errors="replace"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
