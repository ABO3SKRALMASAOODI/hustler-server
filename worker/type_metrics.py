"""Bundled-font advances in libass font-size units, cached across scenes."""
from functools import lru_cache
from pathlib import Path

FILES = {
    'Inter Display Black': 'InterDisplay-Black.ttf',
    'Inter Display ExtraBold': 'InterDisplay-ExtraBold.ttf',
    'Inter Display Bold': 'InterDisplay-Bold.ttf',
    'Anton': 'Anton-Regular.ttf', 'Bebas Neue': 'BebasNeue-Regular.ttf',
    'Archivo Black': 'ArchivoBlack-Regular.ttf', 'Poppins Black': 'Poppins-Black.ttf',
    'Syne ExtraBold': 'Syne-ExtraBold.ttf',
    'Playfair Display Black': 'PlayfairDisplay-Black.ttf',
    'Instrument Serif': 'InstrumentSerif-Regular.ttf',
    'DM Serif Display': 'DMSerifDisplay-Regular.ttf', 'Montserrat': 'Montserrat-Bold.ttf',
    'Plus Jakarta Sans ExtraBold': 'PlusJakartaSans-ExtraBold.ttf',
}
ITALICS = {
    'Inter Display Bold': 'InterDisplay-BoldItalic.ttf',
    'Playfair Display Black': 'PlayfairDisplay-BlackItalic.ttf',
    'Instrument Serif': 'InstrumentSerif-Italic.ttf',
    'DM Serif Display': 'DMSerifDisplay-Italic.ttf',
}


@lru_cache(maxsize=32)
def _font(family, italic=False):
    from PIL import ImageFont
    name = (ITALICS if italic else {}).get(family) or FILES[family]
    return ImageFont.truetype(str(Path(__file__).parent/'fonts'/name), 2048)


@lru_cache(maxsize=32)
def _size_units(family, italic=False):
    """The em share libass scales to the requested size: the OS/2 table's
    usWinAscent + usWinDescent, the hhea ascent + descent where it has none.
    #3360 (19 Dec 2026): hhea alone measured Anton 15% wider than libass
    draws it (hhea 3,083 units, win 3,550), so a title predicted 67% wide
    inked 58%."""
    name = (ITALICS if italic else {}).get(family) or FILES[family]
    try:
        from fontTools.ttLib import TTFont
        font = TTFont(str(Path(__file__).parent/'fonts'/name), lazy=True)
        units = font['head'].unitsPerEm
        os2 = font['OS/2'] if 'OS/2' in font else None
        if os2 is not None and os2.usWinAscent + os2.usWinDescent > 0:
            return (os2.usWinAscent + os2.usWinDescent)/units
        return (font['hhea'].ascent - font['hhea'].descent)/units
    except Exception:  # noqa: BLE001 - PIL's metrics are the fallback
        ascent, descent = _font(family, italic).getmetrics()
        return (ascent + descent)/2048


def width(text, family, px, spacing=0, italic=False):
    # libass normalizes requested size against the font's ascent+descent
    # (_size_units), not the em. A large measuring font avoids integer
    # rounding at mobile preview sizes.
    font = _font(family, italic)
    advance = font.getlength(text)*px/(2048*_size_units(family, italic))
    return advance + max(0, len(text)-1)*spacing


def wrap(text, family, px, usable, spacing=0, italic=False):
    result = []
    for paragraph in text.split('\n'):
        line = ''
        for word in paragraph.split():
            candidate = (line+' '+word).strip()
            if line and width(candidate,family,px,spacing,italic)>usable:
                result.append(line); line = word
            else:
                line = candidate
        result.append(line)
    return result
