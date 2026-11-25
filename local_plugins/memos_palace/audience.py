"""Shared source delivery through existing stores, with per-principal MemOS copies.

Host-only API. The caller owns durable checkpoints and current source admission;
no model tool accepts this API or its identity fields. An uncertain attempt is
never automatically retried. Async acceptance is not ingestion completion.
"""
import copy
import hashlib
import json
import math
import re

import httpx


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


def validate(source):
    fields = {'source_system', 'source_event_id', 'owner_principal_id',
              'participant_principals', 'audience_binding_sha256', 'content',
              'source_id', 'content_sha256'}
    if type(source) is not dict or set(source) != fields:
        raise ValueError('audience_source_schema')
    participants = source['participant_principals']
    if (source['source_system'] not in {'email', 'telegram', 'whatsapp'}
            or type(participants) is not list or not 2 <= len(participants) <= 64
            or any(type(p) is not str or not re.fullmatch(r'[a-z0-9][a-z0-9@.+:_-]{0,254}', p) for p in participants)
            or participants != sorted(set(participants))
            or source['owner_principal_id'] not in participants
            or type(source['content']) is not str or not source['content'].strip()
            or len(source['content']) > 240000
            or type(source['source_event_id']) is not str
            or not re.fullmatch(r'[0-9a-f]{64}:[0-9a-f]{64}', source['source_event_id'])
            or any(type(source[k]) is not str or not re.fullmatch(r'[0-9a-f]{64}', source[k])
                   for k in ('source_id', 'content_sha256', 'audience_binding_sha256'))):
        raise ValueError('audience_source_binding')
    binding = {k: source[k] for k in ('source_system', 'source_event_id',
                                    'owner_principal_id', 'participant_principals')}
    if hashlib.sha256(encoded(binding)).hexdigest() != source['audience_binding_sha256']:
        raise ValueError('audience_source_digest')
    binding['audience_binding_sha256'] = source['audience_binding_sha256']
    if hashlib.sha256(encoded({'binding': binding, 'content': source['content']})).hexdigest() != source['content_sha256']:
        raise ValueError('audience_source_content_changed')
    identity = {'source_system': source['source_system'],
                'source_event_id': source['source_event_id'].split(':', 1)[0]}
    if hashlib.sha256(encoded(identity)).hexdigest() != source['source_id']:
        raise ValueError('audience_source_identity_changed')
    return binding


def write_memos(provider, source, principal):
    if principal not in source['participant_principals']:
        raise PermissionError('audience_nonmember')
    # Fixed requester clients search only their own principal. Materialize an
    # independent copy in that principal's existing private namespace; no client
    # can select a shared cube, and no global Richard namespace receives it unless
    # Richard is an actual participant. Content remains explicitly source-tagged.
    payload = {'user_id': principal, 'writable_cube_ids': [principal],
               'messages': [{'role': 'user', 'content': source['content']}],
               'custom_tags': ['authenticated_source_audience',
                               'source:' + source['source_system'],
                               'audience:' + source['audience_binding_sha256'],
                               'source_id:' + source['source_id'],
                               'content_sha256:' + source['content_sha256']],
               'info': {'source_type': source['source_system'],
                        'ingress_kind': 'authenticated_source_import',
                        'conversation_id': source['source_event_id']},
               'session_id': None, 'async_mode': 'async'}
    with httpx.Client(timeout=120) as client:
        result = client.post(provider._config['memos_api_url'].rstrip('/') + '/product/add',
                             headers=provider._memos_headers(), json=payload)
        result.raise_for_status()
        body = result.json()
    if type(body) is not dict or body.get('code') != 200:
        raise ValueError('audience_memos_unconfirmed')
    rows = body.get('data')
    ids = ([row.get('memory_id') for row in rows]
           if type(rows) is list and all(type(row) is dict for row in rows) else [])
    # Only explicit IDs from the supported add response authorize readback.
    # An asynchronous job ID or arbitrary response string cannot substitute.
    if (not ids or len(ids) > 512
            or any(type(value) is not str or not re.fullmatch(r'[A-Za-z0-9:_-]{1,128}', value) for value in ids)
            or len(set(ids)) != len(ids)):
        ids = []
    return {'response_sha256': hashlib.sha256(encoded(body)).hexdigest(), 'memory_ids': ids}


def confirm_memos(provider, source, principal, receipt):
    """Read stored vectors by accepted IDs through the existing MemOS API."""
    if principal not in source['participant_principals']:
        raise PermissionError('audience_nonmember')
    ids = receipt.get('memory_ids', [])
    if (type(ids) is not list or not ids or len(ids) > 512
            or any(type(value) is not str or not re.fullmatch(r'[A-Za-z0-9:_-]{1,128}', value) for value in ids)
            or len(set(ids)) != len(ids)):
        return None
    with httpx.Client(timeout=45) as client:
        response = client.post(provider._config['memos_api_url'].rstrip('/') + '/product/get_memory_by_ids',
                               headers=provider._memos_headers(), json=ids)
        response.raise_for_status()
        body = response.json()
    if type(body) is not dict or body.get('code') != 200:
        raise ValueError('audience_readback_unconfirmed')
    data = body.get('data')
    memories = data.get('memories') if type(data) is dict else None
    if (type(memories) is not list or len(memories) != len(ids)
            or any(type(item) is not dict or type(item.get('id')) is not str for item in memories)
            or {item['id'] for item in memories} != set(ids)):
        return None
    required_tags = {'authenticated_source_audience', 'source:' + source['source_system'],
                     'source_id:' + source['source_id'],
                     'audience:' + source['audience_binding_sha256'],
                     'content_sha256:' + source['content_sha256']}
    original = ' '.join(source['content'].split())
    for item in memories:
        metadata = item.get('metadata')
        if type(metadata) is not dict or metadata.get('user_id') != principal:
            raise ValueError('audience_readback_member_mismatch')
        tags = metadata.get('tags')
        if type(tags) is not list or any(type(tag) is not str for tag in tags) or not required_tags <= set(tags):
            raise ValueError('audience_readback_source_mismatch')
        sources = metadata.get('sources')
        if (type(sources) is not list or not any(type(row) is dict and type(row.get('content')) is str
                and original in ' '.join(row['content'].split()) for row in sources)):
            raise ValueError('audience_readback_original_missing')
        vector = metadata.get('embedding')
        if (type(vector) is not list or len(vector) != 1024
                or any(type(value) not in (int, float) or not math.isfinite(value) for value in vector)
                or not any(vector)):
            return None
    return {**receipt, 'readback_sha256': hashlib.sha256(encoded(body)).hexdigest(),
            'member_principal': principal, 'content_sha256': source['content_sha256'],
            'vector_dimensions': 1024}


def store(provider, source, *, authorize_current, persist_receipts, previous_receipts=None):
    source = copy.deepcopy(source)
    binding = validate(source)
    if not callable(authorize_current) or not callable(persist_receipts):
        raise ValueError('audience_source_callbacks_required')
    def check():
        if authorize_current(copy.deepcopy(source)) != binding:
            raise PermissionError('audience_current_admission_changed')
    check()
    destinations = ['mempalace'] + ['memos:' + p for p in source['participant_principals']]
    result = {'schema': 'hermes.source-audience-delivery/v1',
              'source_id': source['source_id'], 'content_sha256': source['content_sha256'],
              'audience_binding_sha256': source['audience_binding_sha256'],
              'sinks': {d: {'state': 'not_selected', 'receipt': None} for d in destinations},
              'complete': False}
    if previous_receipts is not None:
        old = copy.deepcopy(previous_receipts)
        if (type(old) is not dict or set(old) != set(result)
                or any(old[k] != result[k] for k in ('schema', 'source_id', 'content_sha256', 'audience_binding_sha256'))
                or type(old['sinks']) is not dict or set(old['sinks']) != set(destinations)):
            raise ValueError('audience_previous_binding_changed')
        for key, receipt in old['sinks'].items():
            if (type(receipt) is not dict or set(receipt) != {'state', 'receipt'}
                    or receipt['state'] not in {'not_selected', 'uncertain', 'accepted', 'stored'}
                    or (receipt['state'] == 'accepted' and key == 'mempalace')
                    or (receipt['state'] in {'accepted', 'stored'} and type(receipt['receipt']) is not dict)
                    or (receipt['state'] in {'not_selected', 'uncertain'} and receipt['receipt'] is not None)):
                raise ValueError('audience_previous_receipt_invalid')
            if key.startswith('memos:') and receipt['state'] == 'stored':
                proof = receipt['receipt']
                if (proof.get('member_principal') != key.removeprefix('memos:')
                        or proof.get('content_sha256') != source['content_sha256']
                        or proof.get('vector_dimensions') != 1024
                        or type(proof.get('memory_ids')) is not list or not proof['memory_ids']
                        or any(type(proof.get(name)) is not str or not re.fullmatch(r'[a-f0-9]{64}', proof[name])
                               for name in ('response_sha256', 'readback_sha256'))):
                    raise ValueError('audience_previous_storage_proof_invalid')
        result['sinks'] = old['sinks']
    def checkpoint():
        result['complete'] = all(x['state'] == 'stored' for x in result['sinks'].values())
        persist_receipts(copy.deepcopy(result))
    for destination in destinations:
        check()
        if destination.startswith('memos:') and result['sinks'][destination]['state'] == 'accepted':
            try:
                confirmed = confirm_memos(provider, source, destination.removeprefix('memos:'),
                                          result['sinks'][destination]['receipt'])
            except Exception:
                confirmed = None
            if confirmed is not None:
                check()
                result['sinks'][destination] = {'state': 'stored', 'receipt': confirmed}
                checkpoint()
        if result['sinks'][destination]['state'] != 'not_selected':
            continue
        transport = provider._authenticated_import_transport() if destination == 'mempalace' else None
        result['sinks'][destination] = {'state': 'uncertain', 'receipt': None}
        checkpoint()
        check()
        try:
            if destination == 'mempalace':
                receipt = provider._mcp_call_endpoint(transport[0], 'hermes/authenticatedAudienceImport',
                    source, authorization_token=transport[1], timeout=120)
                if (type(receipt) is not dict or receipt.get('success') is not True
                        or receipt.get('policy_registered') is not True
                        or any(receipt.get(k) != source[k] for k in ('source_id', 'content_sha256', 'audience_binding_sha256'))):
                    raise ValueError('audience_archive_unconfirmed')
                state = 'stored'
            else:
                receipt = write_memos(provider, source, destination.removeprefix('memos:'))
                state = 'accepted'
        except Exception:
            checkpoint()
            continue
        result['sinks'][destination] = {'state': state, 'receipt': receipt}
        checkpoint()  # Persist accepted IDs before any readback or possible crash.
        if state == 'accepted':
            check()
            try:
                confirmed = confirm_memos(provider, source, destination.removeprefix('memos:'), receipt)
            except Exception:
                confirmed = None
            if confirmed is not None:
                check()
                result['sinks'][destination] = {'state': 'stored', 'receipt': confirmed}
                checkpoint()
    checkpoint()
    return result
