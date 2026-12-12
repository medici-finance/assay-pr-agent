## A. Headline: same judge, same 50 cases, same 173 golden comments
reviewer               tier               profile    TP   FP   FN       P       R      F1 comments  check
Sonnet 5.5             regular at 6,000   strict     46   81   93   36.2%   33.1%   34.6%      140  ok
Sonnet 5.5             regular at 6,000   core       53   81  105   39.6%   33.5%   36.3%      140  ok
Sonnet 5.5             regular at 6,000   all        55   81  118   40.4%   31.8%   35.6%      140  ok
Opus                   regular at 6,000   strict     46   54   93   46.0%   33.1%   38.5%      114  ok
Opus                   regular at 6,000   core       53   54  105   49.5%   33.5%   40.0%      114  ok
Opus                   regular at 6,000   all        57   54  116   51.4%   32.9%   40.1%      114  ok
Sol 6.2                regular at 6,000   strict     35   69  104   33.7%   25.2%   28.8%      116  ok
Sol 6.2                regular at 6,000   core       40   69  118   36.7%   25.3%   30.0%      116  ok
Sol 6.2                regular at 6,000   all        42   69  131   37.8%   24.3%   29.6%      116  ok

## B. By review state

[strict]
state      cases reviewer               golden   TP   FN  recall   FP precision
degraded      37 Sonnet 5.5                112   33   79   29.5%   67     33.0%
degraded      37 Opus                      112   33   79   29.5%   39     45.8%
degraded      37 Sol 6.2                   112   27   85   24.1%   52     34.2%
reviewed      13 Sonnet 5.5                 27   13   14   48.1%   14     48.1%
reviewed      13 Opus                       27   13   14   48.1%   15     46.4%
reviewed      13 Sol 6.2                    27    8   19   29.6%   17     32.0%

[all]
state      cases reviewer               golden   TP   FN  recall   FP precision
degraded      37 Sonnet 5.5                143   42  101   29.4%   67     38.5%
degraded      37 Opus                      143   44   99   30.8%   39     53.0%
degraded      37 Sol 6.2                   143   34  109   23.8%   52     39.5%
reviewed      13 Sonnet 5.5                 30   13   17   43.3%   14     48.1%
reviewed      13 Opus                       30   13   17   43.3%   15     46.4%
reviewed      13 Sol 6.2                    30    8   22   26.7%   17     32.0%

   What made a review `degraded`: files left out of its prompt.
   Sonnet 5.5             37 with files left out
   Opus                   37 with files left out
   Sol 6.2                37 with files left out

## C. Golden comments found, by category
category      golden    Sonnet 5.5          Opus       Sol 6.2
bug               94     27  28.7%     29  30.9%     22  23.4%
concurrency       14      7  50.0%      8  57.1%      9  64.3%
api               13      4  30.8%      4  30.8%      1   7.7%
security          11      6  54.5%      3  27.3%      2  18.2%
style             10      0   0.0%      0   0.0%      0   0.0%
doc_defect         9      3  33.3%      3  33.3%      2  22.2%
data               7      2  28.6%      2  28.6%      1  14.3%
perf               6      2  33.3%      2  33.3%      1  16.7%
speculative        5      2  40.0%      4  80.0%      2  40.0%
test_gap           4      2  50.0%      2  50.0%      2  50.0%

## D. Who finds which golden comments (strict profile)
strict golden comments in play: 139
  Sonnet 5.5+Opus+Sol 6.2                   24
  Sonnet 5.5+Opus                           11
  Sonnet 5.5+Sol 6.2                         0
  Opus+Sol 6.2                               6
  Sonnet 5.5                                11
  Opus                                       5
  Sol 6.2                                    5
  found by none           77
  any of the 3 reviewers: 62/139 = 44.6% strict recall; it would also carry their false positives added together (81 + 54 + 69)

## E. Tokens and time per review (from the receipts)
   Each CLI reports usage in its own shape: Claude splits input into plain, cache-write and cache-read; Codex reports input with a cached part (cache write is 0 where not split out).
reviewer                     input  cache read cache write    output  thinking  calls   elapsed  median s
Sonnet 5.5                 511,434      79,778     431,556    65,348    17,464     50      695s     13.3s
Opus                       515,039      83,426     431,513    95,005    50,970     50     1069s     22.0s
Sol 6.2                  1,010,414     299,008           0    26,351     3,864     50      919s     16.7s

## F. Degradation
   The prompt limit is the run's; a higher tier spends a budget that is a multiple of it.
Sonnet 5.5             prompt limit 6,000 tokens (budget 6,000); 37 cases with files left out (239 files); 239 of 681 changed files never shown
Opus                   prompt limit 6,000 tokens (budget 6,000); 37 cases with files left out (239 files); 239 of 681 changed files never shown
Sol 6.2                prompt limit 6,000 tokens (budget 6,000); 37 cases with files left out (239 files); 239 of 681 changed files never shown

## G. Reviews started, and those refused before one was published
   An attempt record is written for every review a run started. A refused one ends the run, which is resumed past the cases it published.
reviewer               attempts  how they ended
Sonnet 5.5                   50  50 published
Opus                         50  50 published
Sol 6.2                      50  50 published
