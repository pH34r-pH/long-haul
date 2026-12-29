# Computation and structured edits

The [Windows executor](windows-local-executor.md) separates selecting evidence, choosing a calculation, generating edits and checking the candidate. Each step can fail independently. The [Knowledge intake](https://github.com/pH34r-pH/knowledge/blob/6f0e27dfef948c8c70a83e91c628c1b1786fdb77/references/external/long-haul-tools-intake-2026-12-28.md) records fourteen related works and their primary sources.

## What belongs in the host

[PAL](https://arxiv.org/abs/2211.10435) and [Program of Thoughts](https://arxiv.org/abs/2211.12588) delegate numerical work to an interpreter. [FinQA](https://arxiv.org/abs/2109.00122) frames numerical reasoning as producing a program over evidence. Long Haul uses a smaller interface. The model selects an integer expression. The controller restricts the operands and operations and computes the result. No source file, import or command is accessible to the calculator.

Correct execution cannot repair a mistaken premise. A document can contain several prices, two dates or both an old and a current policy. A numeric occurrence check accepts irrelevant quantities. [Faithful CoT](https://arxiv.org/abs/2301.13379) motivates separating translation from solving. [Training Verifiers](https://arxiv.org/abs/2110.14168) and [ARCHER](https://arxiv.org/abs/2611.18494) suggest checking what happens between a model's proposal and its final answer. The current editor sees the computed value and can ignore it. A future contract could bind a verified integer directly to a named replacement slot. That would require an independently specified slot and evidence for the calculation.

## When to abstain

[WTU-Eval](https://arxiv.org/abs/2407.12823) and [When2Call](https://arxiv.org/abs/2504.18851) motivate explicit no-tool cases. A symbol lookup usually needs no arithmetic. A function that must work across a range of inputs needs a general implementation. Computing one example can mislead the editor. Keep skip frequency separate from expression validity. An empty expression means no calculation was performed. It says nothing about whether the available evidence is sufficient to edit.

## Where to apply a grammar

[Grammar-constrained decoding](https://aclanthology.org/2023.emnlp-main.674/) motivates restricting a response to task-specific choices such as existing file paths. [ToolDec](https://arxiv.org/abs/2310.07075) applies constraints to tool syntax. [CRANE](https://arxiv.org/abs/2502.09061) and [Constraint Tax](https://arxiv.org/abs/2606.25605) caution that a grammar can change reasoning or suppress tool use. Long Haul requests separate schemas for the calculation decision and final edit. The structured reasoning control leaves the preliminary answer unconstrained.

[StructureBench](https://ijcai.org/proceedings/2026/267) separates valid syntax from semantic correctness. Long Haul uses independent Git and executable checks. A valid answer can still reference a nonexistent function or replace the wrong text. [Repilot](https://arxiv.org/abs/2309.00608) motivates testing language-aware completions or host-provided source spans before adding more model calls.

## How to compare the modes

1. Hold the admitted sources, tokenizer, model, seed, budgets, evaluator and task revision fixed. Compare guided with structured both with and without the same research questions. Only the final response grammar should change within each pair.
2. Compare structured reasoning with compute on the same inputs. This changes the preliminary prompt, schema and generation allowance as well as the executor. Treat the result as a comparison of complete approaches.
3. Include lookups, missing keys, numeric boundaries, irrelevant numbers and code requiring a general rule. Score proposed expressions, rejected inputs, computed answers and final edits separately. Keep all assigned attempts in the denominator.
4. Report malformed responses, token limits, edit applicability, independently accepted work and total generation cost. Inspect paired regressions as well as gains. Record any prompt revision separately and test on fresh inputs before changing automatic routing.
