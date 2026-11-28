"""Edits site.json the way a site changes between two crawls, for the refresh test in smoke.sh:
a footer edit on most pages (one shared change), a new title and paragraph on /about/, a new post linked from the
home page (with a new image), /category/news/ deleted, and a new nonce on /contact/ (a per-request value, not a change).
/page/2/ is left alone, so with serve.py's ETags it should come back 304 Not Modified.
Usage: python3 mutate.py <port>"""
import json, sys
ORIGIN = f'http://localhost:{sys.argv[1]}'
d = json.load(open('site.json'))
p = d['pages']
for k in p:
    if k not in ('/page/2/', '/contact/'):
        p[k] = p[k].replace('<p>© Example Blog</p>', '<p>© Example Blog</p><p><a href="%s/privacy/">Privacy</a></p>' % ORIGIN)
p['/about/'] = p['/about/'].replace('About - Example Blog', 'About us - Example Blog').replace('<p>All about us.', '<p>All about us, updated.')
p['/'] = p['/'].replace('</article><nav', '</article><article><h2><a href="%s/second-post/">Second post</a></h2></article><nav' % ORIGIN)
p['/second-post/'] = p['/hello-world/'].replace('Hello world', 'Second post').replace('postid-1', 'postid-9').replace(
    '<article><h1>', '<article><img src="%s/wp-content/uploads/2026/11/new.jpg" alt="" /><h1>' % ORIGIN, 1)
d['files']['/wp-content/uploads/2026/11/new.jpg'] = 'JPG'
del p['/category/news/']
p['/contact/'] = p['/contact/'].replace('value="a1b2c3d4e5"', 'value="9f8e7d6c5b"')
json.dump(d, open('site.json', 'w'))
