"""Conservative three-way merge of generated defaults and local configuration."""
import copy


MISSING = object()
TAGGED_LISTS = {('inbounds',), ('outbounds',), ('dns', 'servers'), ('route', 'rule_set')}


def _clone(value):
    return MISSING if value is MISSING else copy.deepcopy(value)


def _tags(value):
    if not isinstance(value, list):
        return None
    result = {}
    for item in value:
        if not isinstance(item, dict) or not isinstance(item.get('tag'), str) or item['tag'] in result:
            return None
        result[item['tag']] = item
    return result


def merge_defaults(previous, current, updated):
    """Local edits/deletions win; ordered rule lists are atomic. Never mutates inputs."""
    conflicts = []

    def merge(old, local, new, path):
        if local == old:
            return _clone(new)
        if local == new or old == new:
            return _clone(local)
        if all(isinstance(value, dict) for value in (old, local, new)):
            result = {}
            for key in dict.fromkeys([*local, *new]):
                value = merge(old.get(key, MISSING), local.get(key, MISSING), new.get(key, MISSING), path+(key,))
                if value is not MISSING:
                    result[key] = value
            return result
        if path in TAGGED_LISTS:
            maps = [_tags(value) for value in (old, local, new)]
            if all(value is not None for value in maps):
                old_map, local_map, new_map = maps
                # Preserve locally chosen order; append genuinely new tagged entries.
                order = dict.fromkeys([*local_map, *new_map])
                result = []
                for tag in order:
                    value = merge(old_map.get(tag, MISSING), local_map.get(tag, MISSING),
                                  new_map.get(tag, MISSING), path+(f'tag={tag}',))
                    if value is not MISSING:
                        result.append(value)
                return result
        conflicts.append('.'.join(path))
        return _clone(local)

    merged = merge(previous, current, updated, ())
    # These are maintained by sb select / sb cdn, independent of template defaults.
    before = {node.get('tag'): node for node in current.get('outbounds', [])}
    for node in merged.get('outbounds', []):
        original = before.get(node.get('tag'))
        if not original:
            continue
        if node.get('tag') == 'proxy-cdn' and 'server' in original:
            node['server'] = original['server']
        if original.get('type') in ('selector', 'urltest'):
            node['type'] = original['type']
            for key in ('default', 'url', 'interval', 'tolerance', 'interrupt_exist_connections'):
                if key in original:
                    node[key] = copy.deepcopy(original[key])
                else:
                    node.pop(key, None)
    return merged, conflicts
