# Third-party software

The [MIT license](LICENSE) covers the original TileLedger code and documentation.
This source distribution contains installation instructions and dependency
pins. Packages, database software and container images are obtained separately
from their upstream publishers and retain their own licenses.

## Runtime packages

[requirements.txt](requirements.txt) pins the Python distributions and their
SHA-256 hashes. Each link points to the corresponding release on PyPI.

| Distribution | Version | License | Purpose |
| --- | --- | --- | --- |
| [Django](https://pypi.org/project/Django/5.2.20/) | 5.2.20 | BSD-3-Clause | Web framework and ORM |
| [asgiref](https://pypi.org/project/asgiref/3.14.0/) | 3.14.0 | BSD-3-Clause | Async compatibility |
| [sqlparse](https://pypi.org/project/sqlparse/0.6.1/) | 0.6.1 | BSD-3-Clause | SQL parsing |
| [Gunicorn](https://pypi.org/project/gunicorn/27.0.1/) | 27.0.1 | MIT | WSGI server |
| [WhiteNoise](https://pypi.org/project/whitenoise/6.12.0/) | 6.12.0 | MIT | Static file serving |
| [psycopg](https://pypi.org/project/psycopg/3.3.11/) | 3.3.11 | LGPL-3.0-only | PostgreSQL adapter |
| [psycopg-binary](https://pypi.org/project/psycopg-binary/3.3.11/) | 3.3.11 | LGPL-3.0-only | Precompiled adapter on supported interpreters |
| [typing-extensions](https://pypi.org/project/typing-extensions/4.16.0/) | 4.16.0 | PSF-2.0 | Typing support on Python versions below 3.13 |
| [tzdata](https://pypi.org/project/tzdata/2026.6/) | 2026.6 | Apache-2.0 | Time zone data on Windows |

## Testing

[requirements-dev.txt](requirements-dev.txt) includes the runtime pins and
these additional test dependencies.

| Distribution | Version | License | Purpose |
| --- | --- | --- | --- |
| [pytest](https://pypi.org/project/pytest/9.2.0/) | 9.2.0 | MIT | Test runner |
| [pytest-django](https://pypi.org/project/pytest-django/4.14.0/) | 4.14.0 | BSD-3-Clause | Django fixtures |
| [iniconfig](https://pypi.org/project/iniconfig/2.3.1/) | 2.3.1 | MIT | Configuration parsing |
| [packaging](https://pypi.org/project/packaging/26.4/) | 26.4 | Apache-2.0 OR BSD-2-Clause | Version handling |
| [pluggy](https://pypi.org/project/pluggy/1.7.0/) | 1.7.0 | MIT | Test extensions |
| [Pygments](https://pypi.org/project/Pygments/2.21.1/) | 2.21.1 | BSD-2-Clause | Test output highlighting |
| [colorama](https://pypi.org/project/colorama/0.4.6/) | 0.4.6 | BSD-3-Clause | Terminal colors on Windows |

## Containers and redistribution

Docker Compose uses the official [Python](https://hub.docker.com/_/python)
and [PostgreSQL](https://hub.docker.com/_/postgres) images. See the
[Python license](https://docs.python.org/3/license.html) and
[PostgreSQL license](https://www.postgresql.org/about/licence/).
System libraries and other components within each image carry their own terms.

If you redistribute a built image, wheels or a packaged installation, review
the licenses and notices in those exact artifacts. Preserve applicable
copyright notices and license texts, including those for native libraries
bundled in binary wheels. For Psycopg, review the
[upstream source](https://github.com/psycopg/psycopg/tree/3.3.11) and
[LGPL version 3](https://www.gnu.org/licenses/lgpl-3.0.html) requirements
for corresponding source and the ability to replace the library.
