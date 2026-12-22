"""Pure replay of lesson progress and evidence for review."""
from collections import defaultdict
from datetime import timedelta

from .. import clock
from .content import view
from .lessons import holders


def fold(events, outline, now):
    course = view(outline)
    points = {(unit.id, point.id): {'status': 'new', 'last_at': None, 'last_result': None}
              for unit in course.units for point in unit.points}
    fingerprints = {(unit.id, point.id): point.key for unit in course.units for point in unit.points}
    successes = defaultdict(set)
    for event in events:
        pair = event['unit_id'], event['point_id']
        if pair not in points or event['point_key'] != fingerprints[pair]:
            continue
        point = points[pair]
        result = event['result']
        stamp = event.get('at') or ''
        at = clock.parse(stamp)
        if point['last_at'] is None or (at is not None and at >= point['last_at']):
            point.update(last_at=at, last_result=result)
        if result == 'success':
            point['status'] = 'known'
            successes[pair].add((event.get('context') or '', stamp[:10]))
        elif result in ('miss', 'assisted') and point['status'] == 'new':
            point['status'] = 'learning'
    for pair, point in points.items():
        status, last_at, last_result = point['status'], point['last_at'], point['last_result']
        count = len(successes.get(pair, ()))
        mastery = status
        if status == 'known':
            mastery = 'mastered' if count >= 2 and last_result == 'success' else 'learned'
        point.update(successes=count, mastery=mastery, review_due=status == 'known' and (
            last_result == 'miss' or (mastery == 'learned' and last_at is not None
                                      and now - last_at >= timedelta(days=3))))
    units, unit_meta = {}, {}
    for unit in course.units:
        progress = [points[unit.id, point.id] for point in unit.points]
        statuses = [point['status'] for point in progress]
        status = ('known' if statuses and all(status == 'known' for status in statuses)
                  else 'learning' if any(status != 'new' for status in statuses) else 'new')
        units[unit.id] = status
        mastery = status
        if status == 'known':
            mastery = 'mastered' if all(point['mastery'] == 'mastered' for point in progress) else 'learned'
        unit_meta[unit.id] = {'mastery': mastery, 'review_due': any(point['review_due'] for point in progress)}
    held = holders(outline)
    counted = [point for (unit_id, _), point in points.items() if unit_id not in held]
    return {'points': points, 'units': units, 'unit_meta': unit_meta,
            'counts': {'points': len(counted), 'known': sum(point['status'] == 'known' for point in counted)}}
