"""Content hashes for a cached page, so two crawls can be compared cheaply (policies/refreshing-from-source.md).

    raw      SHA-256 of the bytes as served. Changes on every fetch on most sites (nonces, cache stamps).
    content  SHA-256 of the page in comparison form: hosting layers reversed (deopt.py), volatile tokens masked and
             whitespace normalised (lib.mask, lib.norm), exactly as the verifier sees it. It changes only when the
             page really changed.
    regions  the same, per region: head, header, main, footer, and `chrome` (the <body> tag and the gaps between
             landmarks). Lets a report say "the footer changed on every page" instead of listing every page.
             None when the page has no header/main/footer landmarks (lib.seg cannot split it).
"""
import hashlib
from lib import mask, norm, seg
import deopt


def _h(text):
    return hashlib.sha256(text.encode('utf8')).hexdigest()


def comparison_form(html):
    return norm(mask(deopt.deopt(html)))


def page_hashes(body):
    """body: bytes or str as cached. Returns {'raw', 'content', 'regions'}."""
    raw = body if isinstance(body, bytes) else body.encode('utf8')
    text = raw.decode('utf8', 'replace')
    t = mask(deopt.deopt(text))
    out = {'raw': hashlib.sha256(raw).hexdigest(), 'content': _h(norm(t)), 'regions': None}
    try:
        s = seg(t)
    except (ValueError, AttributeError):
        return out
    out['regions'] = {
        'head': _h(norm(s['head'])),
        'header': _h(norm(s['header'])),
        'main': _h(norm(s['main'])),
        'footer': _h(norm(s['footer'])),
        'chrome': _h(norm(s['bodyopen'] + '\x00' + s['pre'] + '\x00' + s['mid'] + '\x00' + s['post'] + '\x00' + s['tail'])),
    }
    return out
