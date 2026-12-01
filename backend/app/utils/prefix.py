"""WSGI helper: serve the app both with and without a URL prefix."""


def strip_prefix(wsgi_app, prefix):
    """Wrap ``wsgi_app`` so a leading ``prefix`` is removed from PATH_INFO.

    ``/prefix`` becomes ``/`` and ``/prefix/more`` becomes ``/more``. Anything
    else (including ``/prefixX``) passes through untouched, so requests already
    stripped by a reverse proxy behave as before.
    """
    prefix = '/' + prefix.strip('/')

    def middleware(environ, start_response):
        path = environ.get('PATH_INFO', '')
        if path == prefix or path.startswith(prefix + '/'):
            environ['PATH_INFO'] = path[len(prefix):] or '/'
        return wsgi_app(environ, start_response)

    return middleware
