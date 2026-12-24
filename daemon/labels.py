"""Cross-monitor unique, prefix-free, and arrival-stable hint label generator."""
import math

ALPHABET = "sadfjklewcmpghuiorvn"


def partition_prefixes(monitor_count, alphabet=ALPHABET):
    """Partition disjoint label prefixes across `monitor_count` monitors.

    - For 1 monitor: all single-character prefixes from `alphabet`.
    - For 2..len(alphabet) monitors: disjoint single-character buckets, distributing
      any remainder to the earliest (focused) monitors first.
    - For > len(alphabet) monitors: disjoint 2-character prefixes from alphabet x alphabet.

    Because every monitor owns a disjoint prefix set, labels generated independently
    for each monitor as its scan completes are guaranteed to be:
      1. Globally unique across all monitors.
      2. Globally prefix-free (no monitor's label can be a prefix of another's,
         even if monitors choose different total label lengths).
      3. 100% stable when later monitors arrive (earlier monitors' labels never change).
    """
    if monitor_count <= 0:
        return []
    n_alpha = len(alphabet)
    if monitor_count == 1:
        return [list(alphabet)]
    if monitor_count <= n_alpha:
        base, rem = divmod(n_alpha, monitor_count)
        buckets = []
        idx = 0
        for i in range(monitor_count):
            size = base + (1 if i < rem else 0)
            buckets.append(list(alphabet[idx : idx + size]))
            idx += size
        return buckets

    # Extreme fallback (> 20 monitors): disjoint 2-char prefixes
    pairs = [a + b for a in alphabet for b in alphabet]
    if monitor_count > len(pairs):
        raise ValueError(f"Unsupported monitor count: {monitor_count}")
    base, rem = divmod(len(pairs), monitor_count)
    buckets = []
    idx = 0
    for i in range(monitor_count):
        size = base + (1 if i < rem else 0)
        buckets.append(pairs[idx : idx + size])
        idx += size
    return buckets


def labels_for_monitor(count, prefixes, alphabet=ALPHABET):
    """Generate `count` unique, fixed-length labels using only the given `prefixes`.

    Chooses the shortest suffix length `suf_len >= 0` such that
    `len(prefixes) * (len(alphabet) ** suf_len) >= count`.
    """
    if count <= 0:
        return []
    if not prefixes:
        raise ValueError("prefixes must be non-empty")

    n_pref = len(prefixes)
    n_alpha = len(alphabet)
    suf_len = 0
    capacity = n_pref
    while capacity < count:
        suf_len += 1
        capacity *= n_alpha

    # Total suffix combinations per prefix: n_alpha ** suf_len
    per_prefix = n_alpha ** suf_len
    labels = []
    for i in range(count):
        p_idx, rem = divmod(i, per_prefix)
        chars = [prefixes[p_idx]]
        if suf_len > 0:
            suf = []
            for _ in range(suf_len):
                rem, d = divmod(rem, n_alpha)
                suf.append(alphabet[d])
            chars.extend(reversed(suf))
        labels.append("".join(chars))
    return labels


def make_monitor_labels(item_count, monitor_index, monitor_count, alphabet=ALPHABET):
    """Convenience helper returning `item_count` labels for `monitor_index` of `monitor_count`."""
    if monitor_index < 0 or monitor_index >= monitor_count:
        raise IndexError(f"monitor_index {monitor_index} out of range for {monitor_count}")
    buckets = partition_prefixes(monitor_count, alphabet=alphabet)
    return labels_for_monitor(item_count, buckets[monitor_index], alphabet=alphabet)
