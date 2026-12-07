"""Independent, optional EbookLib reading check for a generated synthetic EPUB."""
import sys
from pathlib import Path
from importlib.metadata import version
import xml.etree.ElementTree as ET

from ebooklib import epub


def main():
    path = Path(sys.argv[1]).resolve(strict=True)
    assert path.name == 'synthetic.epub' and path.parent.name.startswith('bth-m2-roundtrip-')
    book = epub.read_epub(path)
    assert book.get_metadata('DC', 'title')[0][0] == 'Café & <chapter>'
    assert book.get_metadata('DC', 'language')[0][0] == 'es'
    assert len(book.spine) == 1
    chapter = book.get_item_with_id(book.spine[0][0])
    body = ET.fromstring(chapter.get_content()).find('{http://www.w3.org/1999/xhtml}body')
    assert [p.text for p in body.findall('{http://www.w3.org/1999/xhtml}p')] == ['Primero & <segundo>.', 'Después 🌱.']
    print(f'EbookLib {version("EbookLib")}: synthetic EPUB spine, metadata and paragraph order passed')


if __name__ == '__main__':
    main()
