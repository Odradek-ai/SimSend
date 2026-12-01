from app.utils.prefix import strip_prefix


def _seen(path):
    seen = {}

    def inner(environ, start_response):
        seen['path'] = environ['PATH_INFO']
        return []

    strip_prefix(inner, '/app/feedback')({'PATH_INFO': path}, None)
    return seen['path']


def test_strips_prefix_before_api():
    assert _seen('/app/feedback/api/x') == '/api/x'


def test_bare_prefix_becomes_root():
    assert _seen('/app/feedback') == '/'
    assert _seen('/app/feedback/') == '/'


def test_assets_are_stripped():
    assert _seen('/app/feedback/assets/x.js') == '/assets/x.js'


def test_lookalike_prefix_untouched():
    assert _seen('/app/feedbackX') == '/app/feedbackX'


def test_unprefixed_paths_untouched():
    assert _seen('/api/x') == '/api/x'
    assert _seen('/health') == '/health'
