# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2026 GEM Foundation
#
# OpenQuake is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# OpenQuake is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with OpenQuake. If not, see <http://www.gnu.org/licenses/>.
"""
Outcome of the generation of the country impact reports. It is stored in
the datastore, so that the WebUI, the API and the notification email can
explain why a report is missing. This module has no heavy dependencies,
so that it can be imported by the server and by the engine.
"""
import numpy
from openquake.baselib.general import decode

STATUS_KEY = 'impact_report_status'
REPORTS_KEY = 'impact'  # group containing the reports, one per country
GENERATED, SKIPPED, FAILED = 'generated', 'skipped', 'failed'
SEE_LOG = 'see the job log for details'


def save_report_status(dstore, statuses):
    """
    Save the outcome of the report generation, replacing a previous one.

    :param dstore: datastore open in write mode
    :param statuses: a non-empty list of triples (iso3, status, reason);
        the iso3 is empty for an outcome concerning all the countries,
        and then the reason is a full sentence
    """
    if STATUS_KEY in dstore:
        del dstore[STATUS_KEY]
    iso3s, kinds, reasons = zip(*statuses)
    dstore.create_df(STATUS_KEY, [
        ('iso3', numpy.array(iso3s)), ('status', numpy.array(kinds)),
        ('reason', numpy.array(reasons))])


def read_report_status(dstore):
    """
    :param dstore: a datastore
    :returns: a list of dicts with keys iso3, status and reason, or None
        if the reports were not requested or were made by an older engine
    """
    if STATUS_KEY not in dstore:
        return None
    df = dstore.read_df(STATUS_KEY)
    return [{name: decode(value) for name, value in row.items()}
            for row in df.to_dict('records')]


def complete_reports(dstore):
    """
    :param dstore: a datastore
    :returns: the ISO3 codes of the countries whose report can be offered
        for download, i.e. having the report both in PDF and in PNG format
        and, if the status of the reports is stored, marked as generated;
        in this way, the reports left by a failed generation, or by a
        generation whose cleanup failed, are discarded
    """
    if REPORTS_KEY not in dstore:
        return []
    group = dstore[REPORTS_KEY]
    iso3s = [iso3 for iso3 in group
             if 'report_pdf' in group[iso3] and 'report_png' in group[iso3]]
    statuses = read_report_status(dstore)
    if statuses is not None:  # None for the reports of older engines
        generated = {st['iso3'] for st in statuses
                     if st['status'] == GENERATED}
        iso3s = [iso3 for iso3 in iso3s if iso3 in generated]
    return iso3s


def relevant_report_status(statuses):
    """
    :param statuses: the output of read_report_status, possibly None
    :returns: the statuses worth showing to the user; if at least one
        report was generated, the close countries skipped because of
        negligible or no losses are not mentioned
    """
    statuses = statuses or []
    if any(st['status'] == GENERATED for st in statuses):
        return [st for st in statuses if st['status'] != SKIPPED]
    return statuses


def _format_group(kind, reasons):
    # Return the lines for the countries with the given kind of status;
    # reasons is a dictionary reason -> iso3 codes
    codes = ', '.join(iso3 for iso3s in reasons.values() for iso3 in iso3s)
    if kind == GENERATED:
        return [f'Country impact report generated for: {codes}']
    elif kind == FAILED:
        return [f'Country impact report generation failed for: {codes}'
                f' ({SEE_LOG})']
    return ['No country impact report was generated:'] + [
        f"- {reason}: {', '.join(iso3s)}"
        for reason, iso3s in reasons.items()]


def format_report_status(statuses, *kinds):
    """
    :param statuses: the output of read_report_status or of
        relevant_report_status, possibly None
    :param kinds: the kinds of status to keep (all of them if empty)
    :returns: a list of lines of text, where the countries with the same
        outcome are listed together
    """
    lines = []
    groups = {GENERATED: {}, FAILED: {}, SKIPPED: {}}
    for st in statuses or []:
        if kinds and st['status'] not in kinds:
            continue
        if st['iso3']:
            groups[st['status']].setdefault(
                st['reason'], []).append(st['iso3'])
        else:  # an outcome concerning all the countries
            lines.append(st['reason'])
    for kind, reasons in groups.items():
        if reasons:
            lines.extend(_format_group(kind, reasons))
    return lines
