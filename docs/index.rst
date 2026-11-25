RDBMS South Plugin
==================

The ``rdbms`` south plugin polls a relational database with a user-authored SQL
query and converts the result rows into Fledge readings. It targets LIMS, MES,
lab and event data held in relational databases. Readings are buffered by Fledge
and can be delivered to any north destination. Microsoft SQL Server is the
supported database.

Requirements
------------

* Fledge 3.1 or later.
* ``unixodbc`` and the **Microsoft ODBC Driver 18 for SQL Server**
  (``msodbcsql18``). The driver is not a Debian dependency of the package: it
  ships from Microsoft's apt repository under a EULA. Run ``requirements.sh``
  from the repository once per host to install both.
* Use ``msodbcsql18`` 18.3.3.1 or later. Earlier 18.x releases have published
  driver vulnerabilities (CVE-2024-28929 to CVE-2024-29043 and related), fixed in
  18.3.3.1. ``requirements.sh`` installs the newest version in Microsoft's
  repository. Check an existing host with ``dpkg -s msodbcsql18``.
* ``pyodbc``, installed from ``python/requirements-rdbms.txt`` when the package is
  installed.

How it works
------------

Each poll runs the configured SQL through a prepared statement. Watermark values
are always bound as parameters, so the plugin never builds SQL by string
interpolation. The plugin never writes to the source database. If a poll fails,
it returns no readings and leaves the watermark unchanged.

Column roles are declared in the SQL with reserved, case-insensitive aliases:

========================= ================================================================
Alias                     Role
========================= ================================================================
``FLEDGE_TS``             Reading timestamp
``FLEDGE_ASSET``          Asset name (the ``assetName`` setting is used when absent)
``FLEDGE_DP``             Datapoint name column (narrow layout)
``FLEDGE_VALUE``          Value column (narrow layout)
========================= ================================================================

* **Wide layout:** each row is one reading, and every other column becomes a
  datapoint named after the column.
* **Narrow layout:** rows that share an asset and timestamp are pivoted into one
  reading. ``FLEDGE_DP`` names each datapoint and ``FLEDGE_VALUE`` supplies its
  value. The layout is detected from the aliases when ``mode`` is ``auto``.
* **Snapshot:** a query with no timestamp column is re-read on every poll and
  stamped at ingestion time.

NULL values are omitted from the reading. Naive database timestamps are localized
with ``sourceTimezone`` and converted to UTC.

Incremental polling
~~~~~~~~~~~~~~~~~~~

With ``watermarkType`` set to ``datetime`` or ``id``, the query uses the
``{start}`` and ``{end}`` placeholders. ``{start}`` is the saved watermark minus
``overlapSeconds``, and ``{end}`` is the current time minus ``lagSeconds``. The
watermark is saved in a JSON state file in the Fledge data directory. If the SQL
text changes, the old watermark is kept and a warning is logged.

Example:

.. code-block:: sql

   SELECT sampled_at AS FLEDGE_TS, analyte AS FLEDGE_DP, result AS FLEDGE_VALUE
   FROM lab_results
   WHERE sampled_at > {start} AND sampled_at <= {end}

Configuration
-------------

========================== =====================================================
Setting                    Description
========================== =====================================================
``assetName``              Default asset name
``mode``                   ``auto``, ``wide`` or ``narrow``
``adapter``                Database adapter (``mssql``)
``driver``                 ODBC driver name registered with unixODBC
``host``, ``port``         SQL Server address (port 1433 by default)
``database``               Database name
``user``, ``password``     Login. The password is never logged
``encrypt``                Encrypt the connection (on by default)
``trustServerCertificate`` Accept a self-signed certificate (development only)
``odbcExtra``              Extra ODBC options appended as ``key=value;key=value``
``sql``                    The SQL query
``watermarkType``          ``none``, ``datetime`` or ``id``
``overlapSeconds``         Re-read window subtracted from the watermark
``lagSeconds``             Delay applied to ``{end}``
``sourceTimezone``         IANA timezone of naive database timestamps
``timestampFormat``        ``native``, ``epoch_s`` or ``epoch_ms``
``maxRows``                Maximum rows fetched per poll
========================== =====================================================

Special characters in ``user``, ``password``, ``host`` and ``database`` are
escaped when the ODBC connection string is built, so a value such as ``a;b}c``
is passed to the driver as a single value. ``odbcExtra`` is appended as written
and is trusted configuration. Passwords, including any supplied through
``odbcExtra``, are masked in log output.

Security notes
--------------

* Keep ``encrypt`` on, and leave ``trustServerCertificate`` off outside of
  development.
* Use a database login that has read-only access to the tables the query reads.
* Keep unixODBC and ``msodbcsql18`` up to date through the operating system
  package manager and Microsoft's repository.
