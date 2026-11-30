# Arms

An arm is the instruction text the model is given about the server; it is what a run compares.
- `current` (default): the instructions the server itself reports. Nothing is read from this folder.
- `none`: no server instructions; the model gets the neutral frame and the tool list only.
- Any other name `X`: `evals/arms/X.txt` is used INSTEAD of the server's text (lowercase letters, digits, `-`, `_`; one final newline is dropped).
- Tool definitions are the server's own in every arm. The owner writes the experimental texts; none ships here.
