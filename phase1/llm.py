"""The ONLY file that calls OpenAI.
Will contain: call(prompt, schema, stage) -> result; running cost counter; hard spending cap (default $1.00) that raises before a call."""
