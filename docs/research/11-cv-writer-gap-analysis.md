# 11: Why our CVs are not ones you would send, and what is missing (2026-11-29)

This compares the existing research (docs 03, 06, 07, 08, 10) with the writer's code and with the data the writer actually receives. It answers two questions: why the output is correct but not convincing, and what data we lack before the writer can be fixed.

## Bottom line

The biggest problem is upstream of the prompt: **the writer never sees most of the candidate's CV.**

When a CV is uploaded, the extraction step stores each role as a "1-2 sentence description" (`backend/services/cv_aggregator_service.py:587`). The original bullets are not kept anywhere; `cv_documents` holds only a summary. The writer is then asked for 3-4 strong bullets with results for the top role, built from one sentence. It can only:
- pad the sentence out into generic bullets, which is what reads as "correct but unconvincing"; or
- add detail the profile doesn't have, which is where most of part C's unsupported claims came from (doc 07).

Measured in production on 2026-11-29 (read-only, counts only, `scratchpad/tools/profile_facts.py`). There are 18 profiles, 9 of them with experience, holding 47 civilian roles.

| Source of the role | Roles | Text per role (median, P25-P75) | Items | Roles with any number |
|---|---|---|---|---|
| Uploaded CV (`source=cv`) | 26 | **146 chars** (118-256) | 1 | **23%** |
| Ariel conversation (`source=ariel`) | 21 | 248 chars (213-401) | 2 | 48% |

For comparison, a real hired CV carries about 4 bullets of about 90-110 characters per role, roughly 400 characters (doc 06 §28, `tools/cv-sample-stats.txt`). So the writer starts with about a third of what a person would write for the role, and three quarters of uploaded roles have no number to work with.

**The benchmark hides this.** Its invented people (`benchmark/people/*.yaml`) carry 3-5 rich bullets with numbers per role. They go through the same upload path, so they are compressed too, but they start far richer than real users' CVs. Benchmark quality therefore overstates what real users get.

## The writer's prompt against the rules (doc 10)

| Rule | What the writer does today | Problem |
|---|---|---|
| R6: allocate by relevance, recency only breaks ties | Step B allocates by relevance score (`tailor.py:322`), but `tailor.py:551` says "The most recent role carries the most bullets", and the schema hint (`:728`) says "Primary (most recent) role: 3-4 bullets" | The prompt contradicts itself. The code then caps the first entry at 4 bullets and every other entry at 3 (`tailor.py:976`). That cap favours whichever role comes first, which is the most recent |
| Relevance means "has done this job" | Score axis 1 counts keyword matches (4 of 10 points) | A role that shares many words with the ad outranks a role that did the same work in other words |
| R15: 2-3 JD themes guide the whole CV | Missing. There is a "Signal selection doctrine" but no step that picks themes | No through-line, so the bullets read as a list rather than an argument for this job |
| R13-R14: the summary depends on the case | Always written; capped at 360 chars and clipped in code (`tailor.py:966`); **must** contain a number; must close with a "forward-looking signal" | Too short for a pivot or a long career (Ron's comment, 2026-11-29). The forced number pushes the writer to invent one where the profile has none. The "forward-looking" line is the outdated objective in disguise |
| R16-R17: career pivot, overqualification | Partly, through "Narrative rules by JD type" | The CS / PM / Team-lead rules were written for one person, Ron (for example the CS rule forbids "PRD authorship, Python, SQL", and Perach volunteering is named). For other users they are wrong |
| Prompt goal | "maximise ATS match score by ... keyword overlap" (`tailor.py:290`) | The reader that decides is a person (doc 03, doc 10). Keyword overlap is a constraint, not the goal |
| R20: no number, then scope, then quality | Exists in Step 4 and the honesty line | Limited by the input: 77% of uploaded roles have no number |
| Ask the user for missing facts | `missing_data` asks only about blocking gaps (dates, contact details) | It never asks the questions that would make a CV strong: how many accounts, from what baseline, what result |
| Size | The prompt is about 42k characters of rules that accumulated over time | The research found that a longer, stricter prompt doesn't help (doc 06 §10). The contradictions above are a symptom |

## Summary length (Ron, 2026-11-29: "too short, depends on the role")

The sources and our measurements agree that summary length should depend on the case, not be fixed:

| Case | Summary |
|---|---|
| The latest title matches the job and the career is clear | No summary, or a headline line only |
| The usual case | 2-3 sentences, about 250-400 chars. Measured real CVs have a median of 330-390 chars (`tools/cv-sample-stats.txt`) |
| A pivot, a long career that needs a through-line, or thin experience | Up to 4 lines, about 450-500 chars; Israeli guides go up to 3-4 lines (doc 10 R13-R14) |

A hard 360-char cap cuts exactly the cases that need the summary most.

## What data is missing, in order of impact

1. **The full original CV per role (a product gap, fixable in code).**
   - Store every original bullet as written, as a list, not 1-2 sentences.
   - Stored profiles can't be recovered, because the file isn't kept. They need a re-upload or Ariel.
   - Expected effect: the most of anything on this list, since it is the writer's raw material.
2. **Facts that are in no CV (a product gap, fixable by asking).** Most CVs, and uploaded ones in particular, say what the person did, not how much or with what result. Asking targeted questions about the 1-2 most relevant roles for this job ("how many customers, what changed, from what to what") is the only honest way to stronger bullets. Doc 10 reached the same conclusion.
3. **A ground truth for "a good CV for this job" (an evaluation gap).**
   - Today the benchmark checks honesty and form, not persuasiveness.
   - Ron is not a recruiter. He can say "I wouldn't send this" but not "this is the right way to write it", so his verdict can't be the only measure.
   - Options:
     - (a) A real recruiter or hiring manager rates 5-10 CV and job pairs against doc 10's checklist. This one can't be closed from the web.
     - (b) A model judge whose rubric is built from R1-R35, calibrated against a few human verdicts first (as with the honesty checker, doc 07).
     - (c) Interview outcomes from the product itself. That takes time and volume.
4. **Benchmark inputs that look like real users.**
   - The 12 invented people are richer than real CVs.
   - At least some of them should be "thin", with one line per role and no numbers, so we measure what real users get.
5. **Research gaps that the web can't close** (doc 10):
   - no study links bullet allocation, the summary, or the number of skills to interview rates;
   - no first-hand guidance from Israeli agencies (Gotfriends, Ethosia, SQLink);
   - no separation between how a recruiter and a hiring manager read.

   More web research won't change the rules. Only data from 1 and 3 will.

## Order of work this suggests (for approval, nothing done yet)

1. **Extraction keeps the original bullets per role.** Code change plus tests. Free: no model run needed to verify the structure.
2. **Clean up the writer's prompt against doc 10:**
   - fix the self-contradictions on allocation and the code cap;
   - add a themes step;
   - make the summary depend on the case;
   - remove the one-person JD-type rules;
   - change the goal from "ATS score" to "the reader's question".
3. **Targeted questions about the top roles for each job** (an extension of `missing_data`).
4. **Measure on thin and rich inputs, judged by a calibrated rubric plus a human expert.** This needs approval for spend.
