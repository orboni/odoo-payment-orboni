# Part of Orboni's payment provider for Odoo. See LICENSE file for full copyright and licensing details.
"""The check every 15 minutes (the `payment_orboni.cron_check` scheduled action).

Orboni's webhook and the customer's return record a payment. When neither does (the webhook
lost, refused, or no endpoint set up yet, and the customer closed the tab), nothing else would:
Odoo never asks a provider again. Each run, for every Orboni provider in use:

- lists the sessions paid in the last three days, and records those whose transaction is not
  done here yet;
- reads each transaction done in the last two days every six hours, for money that left the
  chain (no webhook needed);
- reads each transaction still waiting (a page opened, a payment confirming, part paid or held)
  every hour for three days: paid, or its page ran out.

Odoo hands the job the time of its last successful run (`lastcall` in the context): a
transaction is read when one of its times (six hours after it was done, twelve…) fell since. A
transaction that cannot be read or recorded is left for the next run; Orboni not answering
stops the run there.

The same file in every Odoo version's module.
"""

import logging
import time
from datetime import datetime, timedelta

from odoo import fields

from . import currencies, flow
from .api import ApiError

_logger = logging.getLogger(__name__)

# A session paid this recently is left to its webhook and the customer's return.
FRESH_SECONDS = 120
LISTED_DAYS = 3
LISTED_PAGES = 3
DONE_DAYS = 2
DONE_EVERY = timedelta(hours=6)
WAITING_DAYS = 3
WAITING_EVERY = timedelta(hours=1)
# Reads of single sessions in one run, besides the list.
MAX_READS = 200
# Orboni not answering this many times in a row ends the run.
MAX_UNANSWERED = 3


def run(env):
    """One run of the check. Never raises: Odoo turns off a scheduled action that keeps failing."""
    now = fields.Datetime.now()
    last = _datetime(env.context.get('lastcall')) or now - timedelta(minutes=15)
    for provider in _providers(env):
        try:
            _check(env, provider, last, now)
        except Exception:  # noqa: BLE001  (the next provider, and the next run, go on)
            _logger.exception("Orboni check: the check of provider %s failed.", provider.id)


def _providers(env):
    Provider = env['payment.provider'].sudo()
    domain = [('code', '=', 'orboni')]
    if 'state' in Provider._fields:  # Odoo 18 and 19; Odoo 20 has `active` (searched by default).
        domain.append(('state', '!=', 'disabled'))
    return Provider.search(domain).filtered(lambda p: (p.orboni_secret_key or '').strip())


def _check(env, provider, last, now):
    api = provider._orboni_api()
    site = flow.site_key(env)
    Tx = env['payment.transaction'].sudo()
    tally = {'recorded': 0, 'read': 0, 'failed': 0, 'unanswered': 0}
    seen = set()

    # 1. Paid at Orboni, not done here.
    after = None
    for _page in range(LISTED_PAGES):
        query = {
            'payment_status': 'paid',
            'created[gte]': int(time.time()) - LISTED_DAYS * 86400,
            'limit': 100,
        }
        if after:
            query['starting_after'] = after
        try:
            listed = api.list_sessions(query)
        except ApiError as error:
            _logger.warning("Orboni check: paid sessions could not be listed: %s", error)
            return
        sessions = [s for s in (listed.get('data') or []) if isinstance(s, dict)]
        for session in sessions:
            if not flow.ours(session, site):
                continue
            completed = int(session.get('completed_at') or 0)
            if completed and completed > time.time() - FRESH_SECONDS:
                continue
            tx = Tx.search([
                ('reference', '=', session['metadata']['odoo_reference']),
                ('provider_id', '=', provider.id),
            ], limit=1)
            if not tx:
                continue
            seen.add(tx.id)
            if tx.state == 'done' or not _same_amount(tx, session):
                continue  # Recorded; or for another amount, which Odoo refuses every time.
            if _record(tx, session, tally):
                tally['recorded'] += 1
                _logger.warning(
                    "Orboni: %s was paid by session %s and not recorded here until now: its webhook did"
                    " not arrive or could not be recorded. If no webhook ever arrives, check the"
                    " endpoint and its signing secret in the Orboni dashboard.",
                    tx.reference, session['id'],
                )
        if not listed.get('has_more') or not sessions:
            break
        after = sessions[-1].get('id')

    # 2. Done, for money that left the chain; 3. still waiting: paid, or ran out.
    done = Tx.search([
        ('provider_id', '=', provider.id),
        ('state', '=', 'done'),
        ('provider_reference', '=like', 'cs_%'),
        ('last_state_change', '>=', now - timedelta(days=DONE_DAYS, hours=1)),
    ], order='last_state_change desc')
    waiting = Tx.search([
        ('provider_id', '=', provider.id),
        ('state', 'in', ('draft', 'pending')),
        ('provider_reference', '=like', 'cs_%'),
        ('create_date', '>=', now - timedelta(days=WAITING_DAYS, hours=1)),
    ], order='create_date desc')
    due = [tx for tx in done if _due(tx.last_state_change, DONE_EVERY, last, now)]
    due += [tx for tx in waiting if _due(tx.create_date, WAITING_EVERY, last, now)]

    for tx in due:
        if tx.id in seen:
            continue
        if tally['read'] >= MAX_READS:
            _logger.warning("Orboni check: %d payments read, the rest wait for the next run.", MAX_READS)
            break
        tally['read'] += 1
        try:
            session = api.get_session(tx.provider_reference)
        except ApiError as error:
            tally['failed'] += 1
            if error.type == 'connection_error' or error.status >= 500:
                tally['unanswered'] += 1
                if tally['unanswered'] >= MAX_UNANSWERED:
                    _logger.warning("Orboni check: Orboni is not answering (%s); the next run goes on.", error)
                    break
            else:
                _logger.warning("Orboni check: session %s of %s could not be read: %s", tx.provider_reference, tx.reference, error)
            continue
        tally['unanswered'] = 0
        if flow.ours(session, site, tx.reference):
            _record(tx, session, tally)

    if tally['recorded'] or tally['failed']:
        _logger.info(
            "Orboni check: %(recorded)d payment(s) recorded that no webhook had, %(read)d read,"
            " %(failed)d to try again.", tally,
        )


def _record(tx, session, tally):
    """The session through Odoo's own entry point; a failure keeps no other waiting."""
    try:
        with tx.env.cr.savepoint():
            tx._orboni_record(session, '')
        return True
    except Exception:  # noqa: BLE001
        tally['failed'] += 1
        _logger.exception("Orboni check: session %s of %s could not be recorded; the next run tries again.", session.get('id'), tx.reference)
        return False


def _same_amount(tx, session):
    currency = str(session.get('currency') or '').upper()
    return currency == tx.currency_id.name and int(session.get('amount_total') or 0) == currencies.minor(tx.amount, currency)


def _due(start, every, last, now):
    """One of `start + every`, `start + 2 × every`… fell after `last`, up to `now`."""
    if not start or now - start < every:
        return False
    since = max(last, start)
    return (now - start) // every > (since - start) // every


def _datetime(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=None, microsecond=0)
    if isinstance(value, str) and value:
        try:
            return datetime.strptime(value[:19], '%Y-%m-%d %H:%M:%S')
        except ValueError:
            return None
    return None
