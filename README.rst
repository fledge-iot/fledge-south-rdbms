==================================
fledge-south-rdbms
==================================

A Fledge south plugin that polls a relational database with a user-authored
SQL query and converts result rows into Fledge readings. Typical uses are
ingesting LIMS, MES, lab and event data held in relational databases, with
store-and-forward buffering at the edge and delivery to any Fledge north
destination.

**Supported databases:** Microsoft SQL Server.

Developed by Industrial Intelligence Group. Licensed under the Apache License 2.0.

See ``DESIGN.md`` for the architecture.

Detailed documentation is in ``docs/index.rst``. Third-party licences are listed in
``THIRD-PARTY-NOTICES``.

Requirements
============

* Fledge >= 3.1
* ``unixodbc`` - the ODBC driver manager. Installed by ``requirements.sh``
  (below); the package itself declares only the ``fledge`` dependency
* ``pyodbc`` - pip-installed from ``python/requirements-rdbms.txt`` by the
  package postinst
* ``backports.zoneinfo`` - same, but only on Python 3.8, where ``zoneinfo`` is
  not yet in the stdlib. Needed by ``source_timezone``; a no-op on 3.9+
* **Microsoft ODBC Driver 18 for SQL Server** (``msodbcsql18`` **18.3.3.1 or
  later**) - *not* a package dependency. It ships from Microsoft's own apt
  repository under a EULA, so it is installed separately by ``requirements.sh``,
  which installs the newest release available. Earlier 18.x releases have known
  driver vulnerabilities, so check an existing host with ``dpkg -s msodbcsql18``:

  .. code-block:: console

     $ ./requirements.sh          # Debian/Ubuntu: unixODBC + msodbcsql18


Building the package
====================

The ``.deb`` is built by the shared Fledge plugin workflow, which
``.github/workflows/build-deb.yml`` calls on every pull request and on pushes
to ``develop``. It packages ``python/fledge/plugins/south/rdbms/`` and installs
the dependencies in ``python/requirements-rdbms.txt`` when the package is
installed.

``.github/workflows/tests.yml`` runs the unit tests on every push and pull
request.

Development
===========

.. code-block:: console

   $ python -m pytest tests/unit -q                 # unit tests, no DB needed
   $ docker compose -f docker-compose.test.yml up -d --wait
   $ python -m pytest tests/integration -q -m integration
   $ python -m ruff check python/ tests/
