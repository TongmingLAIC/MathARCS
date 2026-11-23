-- What a Formalize submission for examples/add_zero.problem.json can look like.
-- It needs only Lean's core library, so it is a good first check of a new machine.
theorem add_zero_nat : ∀ n : Nat, n + 0 = n := by
  intro n
  rfl
