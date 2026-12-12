"""An exact paired test of two sets of golden comments found, by pull request.

    from by_pr import by_pull_request
    gained, lost, p = by_pull_request(found_by_one, found_by_another)

Each argument is the set of golden comments a run found, each a (pull request, comment) pair. Several
comments of one pull request share a review, its verification decisions and the judge's reading of
both, so they are not independent trials: a run that recovers six comments of one pull request and
loses six of another has gained nothing a comment-by-comment test could see, and one that loses six
of a single pull request has lost them once, not six times. Each pull request's net gain, the
comments found that the other run missed less the ones missed that it found, is therefore taken as
one observation and flipped as a whole. Of the 2^m assignments of a sign to the m pull requests with
a net gain or loss, the p-value is the share whose sum lies at least as far from zero as the one
observed. It assumes the pull requests independent and each net as likely to have gone either way.
"""
import collections


def sign_flip_permutation_test(nets):
    """The two-sided exact paired sign-flip permutation test on pull requests' net gains, those of zero left out."""
    nets = list(nets)
    weights = [abs(net) for net in nets if net]
    total, observed = sum(weights), abs(sum(nets))
    # ways[s]: the assignments under which the pull requests signed against the observed direction weigh s.
    ways = [1] + [0] * total
    for weight in weights:
        for s in range(total, weight - 1, -1):
            ways[s] += ways[s - weight]
    far = sum(count for s, count in enumerate(ways) if abs(total - 2 * s) >= observed)
    return far / 2 ** len(weights)


def by_pull_request(found, other):
    """The pull requests with a net gain, those with a net loss, and the paired sign-flip permutation test's p-value."""
    net = collections.Counter(url for url, _ in found - other)
    net.subtract(url for url, _ in other - found)
    return (sum(count > 0 for count in net.values()), sum(count < 0 for count in net.values()),
            sign_flip_permutation_test([count for count in net.values() if count]))
