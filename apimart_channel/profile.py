"""APIMart account registration and read-only balance observations."""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import os
from urllib.parse import urlsplit

from .store import now

DEFAULT_ORIGIN = 'https://api.apimart.ai'


def origin(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        value = DEFAULT_ORIGIN
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError('invalid_api_url')
    parsed = urlsplit(value.strip())
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path.rstrip('/') not in {'', '/v1'}):
        raise ValueError('invalid_api_url')
    port = parsed.port
    canonical = 'https://' + parsed.hostname.lower() + (':' + str(port) if port not in {None, 443} else '')
    raw_allowed = os.environ.get('APIMART_ALLOWED_API_ORIGINS', DEFAULT_ORIGIN)
    allowed = set(filter(None, (item.strip().rstrip('/') for item in raw_allowed.split(','))))
    if canonical not in allowed:
        raise ValueError('api_origin_not_allowed')
    return canonical + '/v1'


def number(value, maximum='1e15'):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)) or len(str(value)) > 32:
        raise ValueError('invalid_amount')
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0 or amount > Decimal(maximum) or amount.as_tuple().exponent < -8:
            raise ValueError('invalid_amount')
        return format(amount, 'f')
    except InvalidOperation:
        raise ValueError('invalid_amount') from None


def timestamp(value):
    if not isinstance(value, str) or datetime.fromisoformat(value).tzinfo is None:
        raise ValueError('observation_timezone_required')
    return value


def registration(value):
    if not isinstance(value, dict) or set(value) - {'membership_tier', 'membership_expiry',
            'observed_at', 'note', 'budget_limit', 'concurrent_limit'}:
        raise ValueError('invalid_registration')
    result = dict(value)
    for field in ('membership_tier', 'note'):
        if field in result and (not isinstance(result[field], str) or len(result[field]) > 2000):
            raise ValueError('invalid_registration')
    if 'concurrent_limit' in result and result['concurrent_limit'] is not None:
        raw_limit = result['concurrent_limit']
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, (int, str)):
            raise ValueError('invalid_registration')
        if isinstance(raw_limit, str):
            raw_str = raw_limit.strip()
            if not raw_str.isascii() or not raw_str.isdigit():
                raise ValueError('invalid_registration')
            raw_limit = int(raw_str)
        if not 1 <= raw_limit <= 20:
            raise ValueError('invalid_registration')
        result['concurrent_limit'] = raw_limit
    expiry = result.get('membership_expiry')
    if expiry is not None and not isinstance(expiry, str):
        raise ValueError('invalid_membership_expiry')
    if expiry:
        if len(expiry) == 10:
            date.fromisoformat(expiry)
        else:
            timestamp(expiry)
    if result.get('observed_at') is not None:
        if not isinstance(result['observed_at'], str):
            raise ValueError('invalid_timestamp')
        if result['observed_at']:
            timestamp(result['observed_at'])
    if result.get('budget_limit') is not None:
        result['budget_limit'] = number(result['budget_limit'])
    return result


def usage(value):
    """Parse APIMart GET /v1/balance response into gateway_observation."""
    if not isinstance(value, dict):
        raise ValueError('invalid_usage')
    data = value.get('data') if isinstance(value.get('data'), dict) else value
    result = {'source': 'apimart_balance', 'observed_at': now(), 'unit': 'USD'}
    if data.get('remain_balance') is not None:
        result['remaining'] = number(data['remain_balance'])
        result['balance'] = result['remaining']
    elif data.get('balance') is not None:
        result['balance'] = number(data['balance'])
        result['remaining'] = result['balance']
    if data.get('remain_credits') is not None:
        result['remain_credits'] = number(data['remain_credits'])
    if data.get('used_balance') is not None:
        result['used_balance'] = number(data['used_balance'])
    if data.get('used_credits') is not None:
        result['used_credits'] = number(data['used_credits'])
    if isinstance(data.get('unlimited_quota'), bool):
        result['unlimited_quota'] = data['unlimited_quota']
    if not any(field in result for field in ('balance', 'remaining', 'remain_credits')):
        raise ValueError('invalid_usage')
    return result
