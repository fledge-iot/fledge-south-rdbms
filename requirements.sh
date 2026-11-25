#!/usr/bin/env bash
# FLEDGE_BEGIN
# See: http://fledge-iot.readthedocs.io/
# FLEDGE_END
#
# Copyright (c) 2026 Industrial Intelligence Group, LLC
# Licensed under the Apache License, Version 2.0
#
# Installs the system dependencies for the fledge-south-rdbms MSSQL adapter on
# Debian/Ubuntu: unixODBC plus the Microsoft ODBC Driver 18 for SQL Server.
#
# The msodbcsql18 package prompts to accept the Microsoft EULA; we accept it
# non-interactively via ACCEPT_EULA=Y. Review the licence terms yourself before
# running this in production:
#   https://learn.microsoft.com/sql/connect/odbc/linux-mac/installing-the-microsoft-odbc-driver-for-sql-server
#
# pyodbc itself is a Python dependency and is installed from
# python/requirements-rdbms.txt.
set -euo pipefail

if ! command -v apt-get >/dev/null 2>&1; then
    echo "requirements.sh: only Debian/Ubuntu (apt-get) is supported." >&2
    echo "Install unixODBC + the Microsoft ODBC Driver 18 for SQL Server manually." >&2
    exit 1
fi

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
    SUDO="sudo"
fi

# shellcheck disable=SC1091
. /etc/os-release

echo "requirements.sh: installing unixODBC and msodbcsql18 for ${ID} ${VERSION_ID}..."

${SUDO} apt-get update
${SUDO} apt-get install -y --no-install-recommends curl gnupg apt-transport-https ca-certificates unixodbc unixodbc-dev

# Microsoft package signing key + repo (keyring-based, no apt-key).
# --yes so a re-run overwrites the existing keyring instead of aborting.
curl -fsSL https://packages.microsoft.com/keys/microsoft.asc \
    | ${SUDO} gpg --dearmor --yes -o /usr/share/keyrings/microsoft-prod.gpg
curl -fsSL "https://packages.microsoft.com/config/${ID}/${VERSION_ID}/prod.list" \
    | ${SUDO} tee /etc/apt/sources.list.d/mssql-release.list >/dev/null

# Microsoft's prod.list carries `signed-by=` only on newer distros (Ubuntu
# 24.04, Debian 12+). On older ones it relies on a globally trusted key, which
# apt no longer honours from a keyring-based install - point it at ours.
if ! grep -q 'signed-by=' /etc/apt/sources.list.d/mssql-release.list; then
    ${SUDO} sed -i \
        's|^deb \[|deb [signed-by=/usr/share/keyrings/microsoft-prod.gpg |' \
        /etc/apt/sources.list.d/mssql-release.list
fi

${SUDO} apt-get update
${SUDO} ACCEPT_EULA=Y apt-get install -y msodbcsql18

# Releases before 18.3.3.1 carry known driver vulnerabilities (CVE-2024-28929
# to CVE-2024-29043 and related). apt installs the newest release, so this only
# triggers when a repository mirror pins an older one.
MIN_MSODBC="18.3.3.1"
installed="$(dpkg-query -W -f='${Version}' msodbcsql18 2>/dev/null || true)"
if [ -n "${installed}" ] && dpkg --compare-versions "${installed}" lt "${MIN_MSODBC}"; then
    echo "requirements.sh: WARNING: msodbcsql18 ${installed} is older than ${MIN_MSODBC} and has known vulnerabilities; upgrade it." >&2
fi

echo "requirements.sh: done. Registered ODBC drivers:"
odbcinst -q -d || true
