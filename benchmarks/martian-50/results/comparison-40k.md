# The 40,000-token runs

The same three reviewers, with the prompt limit at 40,000 tokens: once on the regular tier and once on
the mid tier, whose budget is twice the limit (80,000, with the first prompt held to 70,000). They are
read against the 6,000-token runs of `comparison-6k.md`. Everything else is as there: one manifest,
one golden set (173 comments), the Assay pin `08bf1217` (v0.13.0), the Martian commit `74de5aed`, and
one judge (`claude-sonnet-5-5` through `own_judge.py`).

```sh
python3 analysis/compare.py 'Sonnet 5.5=review-40k-sonnet' 'Opus=review-40k-opus' 'Sol 6.2=review-40k-sol'
python3 analysis/compare.py 'Sonnet 5.5=mid-40k-sonnet' 'Opus=mid-40k-opus' 'Sol 6.2=mid-40k-sol'
python3 analysis/limits.py '6,000 regular=martian-50,martian-50-opus,martian-50-sol' \
                          '40,000 regular=review-40k-sonnet,review-40k-opus,review-40k-sol' \
                          '40,000 mid=mid-40k-sonnet,mid-40k-opus,mid-40k-sol'
```

# 1. The regular tier at 40,000

## A. Headline: same judge, same 50 cases, same 173 golden comments
reviewer               tier               profile    TP   FP   FN       P       R      F1 comments  check
Sonnet 5.5             regular at 40,000  strict     82  110   57   42.7%   59.0%   49.5%      204  ok
Sonnet 5.5             regular at 40,000  core       90  110   68   45.0%   57.0%   50.3%      204  ok
Sonnet 5.5             regular at 40,000  all        93  110   80   45.8%   53.8%   49.5%      204  ok
Opus                   regular at 40,000  strict     78   68   61   53.4%   56.1%   54.7%      169  ok
Opus                   regular at 40,000  core       87   68   71   56.1%   55.1%   55.6%      169  ok
Opus                   regular at 40,000  all        92   68   81   57.5%   53.2%   55.3%      169  ok
Sol 6.2                regular at 40,000  strict     55  117   84   32.0%   39.6%   35.4%      190  ok
Sol 6.2                regular at 40,000  core       60  117   98   33.9%   38.0%   35.8%      190  ok
Sol 6.2                regular at 40,000  all        65  117  108   35.7%   37.6%   36.6%      190  ok

## B. By review state

[strict]
state      cases reviewer               golden   TP   FN  recall   FP precision
degraded       1 Sonnet 5.5                  6    2    4   33.3%    6     25.0%
degraded       1 Opus                        6    1    5   16.7%    2     33.3%
degraded       1 Sol 6.2                     6    1    5   16.7%    4     20.0%
reviewed      49 Sonnet 5.5                133   80   53   60.2%  104     43.5%
reviewed      49 Opus                      133   77   56   57.9%   66     53.8%
reviewed      49 Sol 6.2                   133   54   79   40.6%  113     32.3%

[all]
state      cases reviewer               golden   TP   FN  recall   FP precision
degraded       1 Sonnet 5.5                  6    2    4   33.3%    6     25.0%
degraded       1 Opus                        6    1    5   16.7%    2     33.3%
degraded       1 Sol 6.2                     6    1    5   16.7%    4     20.0%
reviewed      49 Sonnet 5.5                167   91   76   54.5%  104     46.7%
reviewed      49 Opus                      167   91   76   54.5%   66     58.0%
reviewed      49 Sol 6.2                   167   64  103   38.3%  113     36.2%

   What made a review `degraded`: files left out of its prompt.
   Sonnet 5.5             1 with files left out
   Opus                   1 with files left out
   Sol 6.2                1 with files left out

## C. Golden comments found, by category
category      golden    Sonnet 5.5          Opus       Sol 6.2
bug               94     54  57.4%     54  57.4%     35  37.2%
concurrency       14     10  71.4%     10  71.4%      9  64.3%
api               13      7  53.8%      7  53.8%      5  38.5%
security          11      7  63.6%      4  36.4%      3  27.3%
style             10      1  10.0%      1  10.0%      1  10.0%
doc_defect         9      3  33.3%      4  44.4%      3  33.3%
data               7      4  57.1%      3  42.9%      3  42.9%
perf               6      3  50.0%      3  50.0%      1  16.7%
speculative        5      2  40.0%      4  80.0%      4  80.0%
test_gap           4      2  50.0%      2  50.0%      1  25.0%

## D. Who finds which golden comments (strict profile)
strict golden comments in play: 139
  Sonnet 5.5+Opus+Sol 6.2                   40
  Sonnet 5.5+Opus                           24
  Sonnet 5.5+Sol 6.2                         5
  Opus+Sol 6.2                               9
  Sonnet 5.5                                13
  Opus                                       5
  Sol 6.2                                    1
  found by none           42
  any of the 3 reviewers: 97/139 = 69.8% strict recall; it would also carry their false positives added together (110 + 68 + 117)

## E. Tokens and time per review (from the receipts)
   Each CLI reports usage in its own shape: Claude splits input into plain, cache-write and cache-read; Codex reports input with a cached part (cache write is 0 where not split out).
reviewer                     input  cache read cache write    output  thinking  calls   elapsed  median s
Sonnet 5.5                 941,603      81,750     859,753    83,162    14,939     50      994s     17.8s
Opus                       945,214      85,550     859,564   130,392    70,617     50     1600s     29.3s
Sol 6.2                  1,265,012     478,208           0    42,000     4,675     50     1513s     27.1s

## F. Degradation
   The prompt limit is the run's; a higher tier spends a budget that is a multiple of it.
Sonnet 5.5             prompt limit 40,000 tokens (budget 40,000); 1 case with files left out (25 files); 25 of 681 changed files never shown
Opus                   prompt limit 40,000 tokens (budget 40,000); 1 case with files left out (25 files); 25 of 681 changed files never shown
Sol 6.2                prompt limit 40,000 tokens (budget 40,000); 1 case with files left out (25 files); 25 of 681 changed files never shown

## G. Reviews started, and those refused before one was published
   An attempt record is written for every review a run started. A refused one ends the run, which is resumed past the cases it published.
reviewer               attempts  how they ended
Sonnet 5.5                   50  50 published
Opus                         50  50 published
Sol 6.2                      50  50 published

# 2. The mid tier at 40,000

## A. Headline: same judge, same 50 cases, same 173 golden comments
reviewer               tier               profile    TP   FP   FN       P       R      F1 comments  check
Sonnet 5.5             mid at 40,000      strict     58   64   81   47.5%   41.7%   44.4%      136  ok
Sonnet 5.5             mid at 40,000      core       64   64   94   50.0%   40.5%   44.8%      136  ok
Sonnet 5.5             mid at 40,000      all        66   64  107   50.8%   38.2%   43.6%      136  ok
Opus                   mid at 40,000      strict     75   57   64   56.8%   54.0%   55.4%      139  ok
Opus                   mid at 40,000      core       80   57   78   58.4%   50.6%   54.2%      139  ok
Opus                   mid at 40,000      all        84   57   89   59.6%   48.6%   53.5%      139  ok
Sol 6.2                mid at 40,000      strict     54  119   85   31.2%   38.8%   34.6%      181  ok
Sol 6.2                mid at 40,000      core       59  119   99   33.1%   37.3%   35.1%      181  ok
Sol 6.2                mid at 40,000      all        64  119  109   35.0%   37.0%   36.0%      181  ok

## B. By review state

[strict]
state      cases reviewer               golden   TP   FN  recall   FP precision
degraded       3 Sonnet 5.5                 10    4    6   40.0%    4     50.0%
degraded       1 Opus                        6    2    4   33.3%    1     66.7%
degraded       1 Sol 6.2                     6    1    5   16.7%    5     16.7%
reviewed      47 Sonnet 5.5                129   54   75   41.9%   60     47.4%
reviewed      49 Opus                      133   73   60   54.9%   56     56.6%
reviewed      49 Sol 6.2                   133   53   80   39.8%  114     31.7%

[all]
state      cases reviewer               golden   TP   FN  recall   FP precision
degraded       3 Sonnet 5.5                 12    4    8   33.3%    4     50.0%
degraded       1 Opus                        6    2    4   33.3%    1     66.7%
degraded       1 Sol 6.2                     6    1    5   16.7%    5     16.7%
reviewed      47 Sonnet 5.5                161   62   99   38.5%   60     50.8%
reviewed      49 Opus                      167   82   85   49.1%   56     59.4%
reviewed      49 Sol 6.2                   167   63  104   37.7%  114     35.6%

   What made a review `degraded`: files left out of its prompt; on a tier with a verification pass, findings published without it.
   Sonnet 5.5             1 with files left out; 2 with findings published unverified
   Opus                   1 with files left out; 0 with findings published unverified
   Sol 6.2                1 with files left out; 0 with findings published unverified

## C. Golden comments found, by category
category      golden    Sonnet 5.5          Opus       Sol 6.2
bug               94     36  38.3%     55  58.5%     37  39.4%
concurrency       14     11  78.6%      7  50.0%      8  57.1%
api               13      8  61.5%      7  53.8%      5  38.5%
security          11      2  18.2%      3  27.3%      1   9.1%
style             10      0   0.0%      1  10.0%      1  10.0%
doc_defect         9      3  33.3%      3  33.3%      2  22.2%
data               7      1  14.3%      3  42.9%      3  42.9%
perf               6      3  50.0%      2  33.3%      2  33.3%
speculative        5      2  40.0%      3  60.0%      4  80.0%
test_gap           4      0   0.0%      0   0.0%      1  25.0%

## D. Who finds which golden comments (strict profile)
strict golden comments in play: 139
  Sonnet 5.5+Opus+Sol 6.2                   27
  Sonnet 5.5+Opus                           16
  Sonnet 5.5+Sol 6.2                         5
  Opus+Sol 6.2                              18
  Sonnet 5.5                                10
  Opus                                      14
  Sol 6.2                                    4
  found by none           45
  any of the 3 reviewers: 94/139 = 67.6% strict recall; it would also carry their false positives added together (64 + 57 + 119)

## E. Tokens and time per review (from the receipts)
   Each CLI reports usage in its own shape: Claude splits input into plain, cache-write and cache-read; Codex reports input with a cached part (cache write is 0 where not split out).
reviewer                     input  cache read cache write    output  thinking  calls   elapsed  median s
Sonnet 5.5               2,639,460     246,886   2,392,378   152,576    55,296     98     1429s     27.5s
Opus                     2,630,480     165,967   2,464,319   188,335    86,678     97     1961s     39.4s
Sol 6.2                  3,014,600   1,076,608           0    75,204     6,611     98     2570s     50.1s

## F. Degradation
   The prompt limit is the run's; a higher tier spends a budget that is a multiple of it.
Sonnet 5.5             prompt limit 40,000 tokens (budget 80,000); 1 case with files left out (4 files); 4 of 681 changed files never shown
Opus                   prompt limit 40,000 tokens (budget 80,000); 1 case with files left out (4 files); 4 of 681 changed files never shown
Sol 6.2                prompt limit 40,000 tokens (budget 80,000); 1 case with files left out (4 files); 4 of 681 changed files never shown

## G. Reviews started, and those refused before one was published
   An attempt record is written for every review a run started. A refused one ends the run, which is resumed past the cases it published.
reviewer               attempts  how they ended
Sonnet 5.5                   53  50 published; 3 refused: model-unavailable
Opus                         50  50 published
Sol 6.2                      50  50 published

# 3. What the limit changed, and what the tier changed

Judge: Claude Code `claude-sonnet-5-5` through our own judge. Strict profile: 139 golden comments over 50 pull requests.

## A. Strict profile, by configuration
configuration      reviewer    comments   TP   FP   FN       P       R      F1  left out  files
6,000 regular      Sonnet 5.5       140   46   81   93   36.2%   33.1%   34.6%        37    239
6,000 regular      Opus             114   46   54   93   46.0%   33.1%   38.5%        37    239
6,000 regular      Sol 6.2          116   35   69  104   33.7%   25.2%   28.8%        37    239
40,000 regular     Sonnet 5.5       204   82  110   57   42.7%   59.0%   49.5%         1     25
40,000 regular     Opus             169   78   68   61   53.4%   56.1%   54.7%         1     25
40,000 regular     Sol 6.2          190   55  117   84   32.0%   39.6%   35.4%         1     25
40,000 mid         Sonnet 5.5       136   58   64   81   47.5%   41.7%   44.4%         1      4
40,000 mid         Opus             139   75   57   64   56.8%   54.0%   55.4%         1      4
40,000 mid         Sol 6.2          181   54  119   85   31.2%   38.8%   34.6%         1      4

## B. Each configuration against its baseline, reviewer by reviewer (strict profile)
   A configuration's baseline is the regular-tier one before it with the same prompt limit, and else 6,000 regular.
   `gained` and `lost` count golden comments. `p by PR` is an exact paired sign-flip permutation test on each pull request's net gain, which is
   taken as one observation, since a pull request's comments share one review; `PRs +/-` are the pull requests with a
   net gain and with a net loss. Where a baseline is not the regular tier at the configuration's own limit, the line
   under the comparison names the tier and the prompt limit of each.

40,000 regular against 6,000 regular:
   Both are the regular tier, at 6,000 tokens and at 40,000 tokens: the prompt limit alone differs.
reviewer                        F1                 recall  gained  lost  p by PR  PRs +/-
Sonnet 5.5   +15.0% [ +7.8%, +21.8%] +25.9% [+15.6%, +35.0%]  41 gained   5 lost  0.0001   22/4   excludes zero
Opus         +16.2% [ +7.1%, +25.7%] +23.0% [+12.9%, +32.9%]  35 gained   3 lost  0.0002   17/2   excludes zero
Sol 6.2       +6.6% [ -3.2%, +16.7%] +14.4% [ +3.0%, +25.6%]  29 gained   9 lost  0.0343   12/6   includes zero

   The golden comments gained and lost, and where:
   reviewer    gained  in left-out cases alike in size and coverage name a left-out file lost found again
   Sonnet 5.5      41                 38                          3                    3    5     41 of 46
   Opus            35                 34                          1                    2    3     43 of 46
   Sol 6.2         29                 28                          1                    1    9     26 of 35

40,000 mid against 40,000 regular:
reviewer                        F1                 recall  gained  lost  p by PR  PRs +/-
Sonnet 5.5    -5.1% [-12.8%,  +2.8%] -17.3% [-27.0%,  -6.6%]   9 gained  33 lost  0.0072    5/18  includes zero
Opus          +0.6% [ -4.1%,  +5.0%]  -2.2% [ -8.0%,  +3.0%]  10 gained  13 lost  0.6133    5/7   includes zero
Sol 6.2       -0.8% [ -6.4%,  +4.9%]  -0.7% [ -8.0%,  +7.3%]  11 gained  12 lost  1.0000    8/9   includes zero

   The golden comments gained and lost, and where:
   reviewer    gained  in left-out cases alike in size and coverage name a left-out file lost found again
   Sonnet 5.5       9                  1                          0                    0   33     49 of 82
   Opus            10                  2                          0                    0   13     65 of 78
   Sol 6.2         11                  0                          0                    0   12     43 of 55

## C. Reviewers against each other, within a configuration (strict F1, cluster bootstrap)

6,000 regular:
   Sonnet 5.5 minus Opus:  -3.9% [-11.8%,  +2.9%] includes zero
   Sonnet 5.5 minus Sol 6.2:  +5.8% [ -2.0%, +12.4%] includes zero
   Opus minus Sol 6.2:  +9.7% [ +3.2%, +15.9%] excludes zero
   any of the three: 62/139 = 44.6%, carrying 81 + 54 + 69 false positives

40,000 regular:
   Sonnet 5.5 minus Opus:  -5.2% [-11.5%,  +1.2%] includes zero
   Sonnet 5.5 minus Sol 6.2: +14.2% [ +7.1%, +21.2%] excludes zero
   Opus minus Sol 6.2: +19.4% [+13.6%, +25.6%] excludes zero
   any of the three: 97/139 = 69.8%, carrying 110 + 68 + 117 false positives

40,000 mid:
   Sonnet 5.5 minus Opus: -10.9% [-19.2%,  -2.0%] excludes zero
   Sonnet 5.5 minus Sol 6.2:  +9.8% [ +1.5%, +18.4%] excludes zero
   Opus minus Sol 6.2: +20.7% [+13.5%, +28.2%] excludes zero
   any of the three: 94/139 = 67.6%, carrying 64 + 57 + 119 false positives

## D. Control: the cases whose two reviews are alike in estimated prompt size and coverage
   Both reviews are of one tier; neither left a file out of the case; each records an estimate of its prompt,
   the same one, over the same files. A receipt records that estimate and the counts of the case's files, and
   no hash of the prompt's text: two prompts of one size can differ in wording. These cases hold the estimated
   size and the coverage still, and not the prompt. Whatever differs on them is read as the reviewer's and the
   judge's run-to-run variation, which the other gains are read against.

40,000 regular against 6,000 regular:
   Assay revision: every run compared was reviewed under 08bf1217.
reviewer          alike  golden  baseline TP/FP/FN     later TP/FP/FN gained lost
Sonnet 5.5           13      27       (13, 14, 14)       (14, 18, 13)      3    2
Opus                 13      27       (13, 15, 14)       (14, 13, 13)      1    0
Sol 6.2              13      27        (8, 17, 19)        (9, 16, 18)      1    0

40,000 mid against 40,000 regular:
   Assay revision: every run compared was reviewed under 08bf1217.
   none: no case has two reviews alike in size and coverage in these runs

## E. Tokens and time per review, from the receipts
configuration      reviewer         input cache read cache write   output  calls median s  p90 s total h  attempts  refused
6,000 regular      Sonnet 5.5     511,434     79,778     431,556   65,348     50     13.3     20    0.19        50        0
6,000 regular      Opus           515,039     83,426     431,513   95,005     50     22.0     30    0.30        50        0
6,000 regular      Sol 6.2      1,010,414    299,008           0   26,351     50     16.7     31    0.26        50        0
40,000 regular     Sonnet 5.5     941,603     81,750     859,753   83,162     50     17.8     28    0.28        50        0
40,000 regular     Opus           945,214     85,550     859,564  130,392     50     29.3     51    0.44        50        0
40,000 regular     Sol 6.2      1,265,012    478,208           0   42,000     50     27.1     56    0.42        50        0
40,000 mid         Sonnet 5.5   2,639,460    246,886   2,392,378  152,576     98     27.5     41    0.40        53        3
40,000 mid         Opus         2,630,480    165,967   2,464,319  188,335     97     39.4     60    0.54        50        0
40,000 mid         Sol 6.2      3,014,600  1,076,608           0   75,204     98     50.1     74    0.71        50        0

## F. The mid tier's own steps, beside its baseline (receipts)
   The mid tier asks for surrounding code and call sites beside the change, caps a review at six findings, and verifies
   them with a second pass; what that pass drops is not published. The regular tier sends the change alone and caps at twelve.
   Each mid-tier configuration is read against the baseline section B reads it against, and the line under the
   comparison names the tier and the prompt limit of that baseline.

40,000 mid against 40,000 regular:
   The baseline is the regular tier at 40,000 tokens: the tier alone differs.
reviewer    tier      findings before  after  dropped  reviews cut  published  at cap  cap  published unverified  description  surrounding  call sites
Sonnet 5.5  mid                   155    136       19           16        136       3    6                     2           50           50          48
Sonnet 5.5  regular               204    204        0            0        204       1   12                     0            -            -           -
Opus        mid                   144    139        5            4        139       4    6                     0           50           50          48
Opus        regular               169    169        0            0        169       0   12                     0            -            -           -
Sol 6.2     mid                   188    181        7            6        181       9    6                     0           50           50          48
Sol 6.2     regular               190    190        0            0        190       0   12                     0            -            -           -

   The strict golden comments the baseline (40,000 regular) found and the mid tier lost, by what the mid review of
   that case did. A cut review had a finding dropped by its verification pass; what that pass dropped is not kept.
   Sonnet 5.5   33 lost:  18 in a review the verification pass cut,   1 in a review at the cap of six,  14 in another;   9 gained
   Opus         13 lost:   1 in a review the verification pass cut,   1 in a review at the cap of six,  11 in another;  10 gained
   Sol 6.2      12 lost:   3 in a review the verification pass cut,   5 in a review at the cap of six,   4 in another;  11 gained
