# Examples · 示例

Two known, elementary statements for trying the platform. Neither is an open problem.
两个已知的初等命题，用来试用平台；它们都不是开放问题。

```bash
matharcs add --file examples/add_zero.problem.json     # pins the Lean target "∀ n : Nat, n + 0 = n"
matharcs formalize --problem add-zero                  # Lean core only: a first check of the Lean setup

matharcs add --file examples/odd_sum.problem.json
matharcs solve --problem odd-sum --budget-time 20m
matharcs formalize --problem odd-sum --proof examples/odd_sum.proof.md   # needs Mathlib
```

`add_zero.lean` shows what a passing submission for the first problem looks like.
`add_zero.lean` 展示了第一个问题的一份可通过检验的提交。
