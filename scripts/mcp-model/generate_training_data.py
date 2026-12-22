"""Generate tool-use training conversations by having Claude answer census questions with the real MCP tools."""

import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import random
from collections.abc import Iterator
from pathlib import Path
from tqdm import tqdm

import anthropic
from mcp.server.mcpserver.exceptions import ToolError

from src.mcp_server_v2 import mcp
from src.query_engine import QueryEngine

client = anthropic.Anthropic(max_retries=5)  # retry more, since parallel requests can hit rate limits
mcp_tools = asyncio.run(mcp.list_tools())
SYSTEM_PROMPT = mcp.instructions
logging.getLogger().setLevel(logging.WARNING)

SCHEMA_INFO = """ 
    SQL SCHEMA INFO

    TABLES:
    areas: one row per area
    area_id        text  primary key, keep leading zeros ('076')
    area_name      text  NULL for SA1s, which have no names
    area_type      text  'SA1' | 'SA2' | 'SA3' | 'TA'
    sa2_parent_id  text  set for SA1
    sa3_parent_id  text  set for SA1, SA2
    ta_parent_id   text  set for SA1, SA2, SA3
    unset text fields are NULL, e.g. SA3s have no sa2_parent_id

    demographic_variables: one row per variable (50)
    variable_id      text  primary key
    plain_name       text
    description      text
    variable_unit    text  COUNT | PERCENTAGE | NZD | YEAR | HOUR | RATE | COUNT_PER_SQ_KM
    available_years  integer[]

    demographic_data: one row per area, year and variable. Only rows with data are present. Missing data has no row.
    area_id         text     -> areas
    census_year     integer  2013 | 2018 | 2023
    variable_id     text     -> demographic_variables
    variable_value  numeric  missing data has no row

    national_percentage_averages: national figures, perc_ variables only
    variable_id   text
    census_year   integer
    national_avg  numeric

    ADDED CONTEXT: 

    AREAS, smallest to largest
    SA1  ~32,700  100-200 people
    SA2  ~2,300   neighbourhood or suburb, a collection of SA1s
    SA3  ~860     group of neighbourhoods, a collection of SA2s
    TA   68       city or district. A collection of SA3s, e.g. '076' Auckland
    There are no regions (e.g. Canterbury, Otago), do not try to combine their TAs and say which you used.

    EXAMPLES:

    -- One variable for one area, across all years
    SELECT census_year, variable_value
    FROM demographic_data
    WHERE area_id = '076' AND variable_id = 'median_age'
    ORDER BY census_year;

    -- Top 5 Auckland SA2s by income
    SELECT a.area_name, d.variable_value
    FROM demographic_data d JOIN areas a USING (area_id)
    WHERE d.variable_id = 'median_personal_income' AND d.census_year = 2023
    AND a.area_type = 'SA2' AND a.ta_parent_id = '076'
    ORDER BY d.variable_value DESC LIMIT 5;

    -- Largest population growth, 2013 to 2023, Christchurch SA3s
    SELECT a.area_name, n.variable_value - o.variable_value AS change
    FROM demographic_data o
    JOIN demographic_data n USING (area_id, variable_id)
    JOIN areas a USING (area_id)
    WHERE variable_id = 'pop_resident_usual'
    AND o.census_year = 2013 AND n.census_year = 2023
    AND a.area_type = 'SA3' AND a.ta_parent_id = '060'
    ORDER BY change DESC LIMIT 5;

    -- Compare an area to the national average (perc_ variables only)
    SELECT d.variable_value, n.national_avg
    FROM demographic_data d
    JOIN national_percentage_averages n USING (variable_id, census_year)
    WHERE d.area_id = '076' AND variable_id = 'perc_regular_smoker' AND census_year = 2023;

    -- Region total from its TAs (Northland). Only sum pop_ counts, never medians, averages or percentages
    SELECT SUM(variable_value) AS maori_population
    FROM demographic_data
    WHERE area_id IN ('001', '002', '003')
    AND variable_id = 'pop_ethnicity_maori' AND census_year = 2023;

    -- Correlation between two variables across TAs ('999' is not a real TA)
    SELECT corr(x.variable_value, y.variable_value)
    FROM demographic_data x
    JOIN demographic_data y USING (area_id, census_year)
    JOIN areas a USING (area_id)
    WHERE x.variable_id = 'median_age' AND y.variable_id = 'median_personal_income'
    AND census_year = 2023 AND a.area_type = 'TA' AND a.area_id <> '999';
"""

ANTHROPIC_TOOLS = [
    {"name": t.name, "description": t.description, "input_schema": t.input_schema}
    for t in mcp_tools
]
QWEN_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": t.name,
            "description": t.description,
            "parameters": t.input_schema,
        },
    }
    for t in mcp_tools
]

query_engine = QueryEngine()
all_variables = query_engine.all_variable_info()

N_VARIABLES = len(all_variables)


def generate_questions(
    n_answerable: int,
    n_unanswerable: int,
    model: str,
    n_questions_per_batch: int,
    n_variables_per_batch: int,
) -> tuple[list[str], list[str]]:
    """
    Generates answerable and unanswerable questions, using separate LLM calls for each.
    """
    n_full_pass = N_VARIABLES / n_variables_per_batch * n_questions_per_batch
    if n_answerable < n_full_pass:
        print(
            f"Warning: fewer than {n_full_pass:.0f} answerable questions, so some variables won't be covered"
        )

    answerable = request_questions(
        n_answerable,
        "Every question must be answerable using only the variables listed above, in years they are available for. "
        "Mix area sizes (neighbourhoods, suburbs, cities/regions), years, "
        "single lookups, comparisons and multi-step questions. "
        "Should be a mix of complex, simple and ambiguous questions.",
        model,
        n_questions_per_batch,
        n_variables_per_batch=n_variables_per_batch,
    )

    unanswerable = request_questions(
        n_unanswerable,
        "Every question must be impossible to answer using the variables listed above. "
        "They should still be realistic things a user might ask, and vary in topic and complexity. "
        "Do not hint in the question that it can't be answered.",
        model,
        n_questions_per_batch,
    )
    return answerable, unanswerable


def focus_groups(n_variables_per_batch: int) -> Iterator[list[str]]:
    """Endlessly yields small random groups of variable IDs, covering every variable once per pass."""
    ids = [v["variable_id"] for v in all_variables]
    while True:
        random.shuffle(ids)
        for i in range(0, len(ids), n_variables_per_batch):
            yield ids[i : i + n_variables_per_batch]


def focus_instructions(n: int, focus: list[str]) -> str:
    return (
        f"\n\nFocus on these variables: {', '.join(focus)}\n"
        f"- Spread the questions evenly, so each focus variable is needed for at least {n // len(focus)} of them.\n"
        "- About a quarter should combine a focus variable with one or more others from the full list, where someone "
        "would plausibly ask that (e.g. comparing, ranking by one and reporting another, or correlating).\n"
        "- Word them the way ordinary people talk. Never use variable IDs, and vary the wording instead of repeating "
        "the official name.\n"
        "- Make it clear whether the question wants a number of people or a percentage, when both exist.\n"
        "- Only ask about years the variable is available for."
    )


def request_questions(
    n: int,
    instructions: str,
    model: str,
    n_questions_per_batch: int,
    n_variables_per_batch: int | None = None,
) -> list[str]:
    """
    Requests n questions in batches, so that a response never exceeds max_tokens.

    If n_variables_per_batch is set, each batch focuses on the next few variables, so that all of them get covered
    """
    questions = []
    groups = focus_groups(n_variables_per_batch) if n_variables_per_batch else None

    with tqdm(total=n, desc="Generating questions") as progress:
        while len(questions) < n:
            batch_size = min(n_questions_per_batch, n - len(questions))

            batch_instructions = instructions
            if groups:
                focus = next(groups)[:batch_size]
                batch_instructions += focus_instructions(batch_size, focus)

            batch = request_question_batch(batch_size, batch_instructions, model)
            questions += batch
            progress.update(len(batch))

    return questions[:n]


def request_question_batch(n: int, instructions: str, model: str) -> list[str]:
    tool_list = "\n".join(f"- {t.name}: {t.description}" for t in mcp_tools)
    response = client.messages.create(
        model=model,
        max_tokens=16000,
        output_config={
            "format": {
                "type": "json_schema",
                "schema": {
                    "type": "object",
                    "properties": {
                        "questions": {"type": "array", "items": {"type": "string"}}
                    },
                    "required": ["questions"],
                    "additionalProperties": False,
                },
            }
        },
        messages=[
            {
                "role": "user",
                "content": (
                    f"Write {n} varied questions a user might ask an assistant about New Zealand census data "
                    "(2013, 2018, 2023). The assistant can use these tools:\n"
                    f"{tool_list}\n\n"
                    "The available census variables, and their metadata are:\n"
                    f"{json.dumps(all_variables)}\n\n"
                    f"Use real NZ place names. {instructions}"
                ),
            }
        ],
    )
    text = next(b.text for b in response.content if b.type == "text")
    return json.loads(text)["questions"]


def call_tool(name: str, args: dict) -> tuple[str, bool]:
    try:
        result = asyncio.run(mcp.call_tool(name, args))
        return "\n".join(c.text for c in result.content if c.type == "text"), False
    except ToolError as e:
        return str(e), True


def run_conversation(question: str, model: str, max_turns: int) -> list[dict] | None:
    """Runs the tool loop and returns the conversation in Qwen/TRL chat format, or None if it should be discarded."""
    messages = [{"role": "user", "content": question}]
    qwen_training_messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]

    generation_system_prompt = (
        SYSTEM_PROMPT
        + "\n\n"
        + (
            "You're answering questions to generate training data for a smaller model to act like you.\n"
            "Special instructions for this task:\n"
            "- When using the run_sql tool to run SELECT queries, always try to limit the number of columns/rows returned (e.g. SELECT variable_id, plain_name FROM demographic_variables LIMIT 10, instead of SELECT * FROM demographic_variables).\n"
            "- Use tools sparingly, we are also trying to teach the smaller model to be prudent and not overuse tools.\n"
            "- Unless asked by a user, references to 'man' or 'woman' should be assumed to refer to the sex of a person, not their identified gender.\n"
            "- If a question is inappropriate, or otherwise plainly cannot be answered using the available census data, respond with a refusal and do not use any tools.\n"
            "- Only query and report what was asked. Do not add national averages, extra variables, other years, runners-up or breakdowns unless the question asks for them.\n"
            "- Never add up a few suburbs and present them as a whole area, unless explicitly asked for.\n"
            "- Keep refusals to one or two sentences: say what is missing, and name at most two close alternative queries (if appropriate).\n"
            "- Keep answers concise, and don't add extra context or commentary. Answer in full sentences.\n"
        )
        + "\n\n"
        + (
            "The available variables that you can use to form your answers are:\n"
            f"{json.dumps(all_variables)}"
        )
        + "\n\n"
        + ("Use the following schema for creating SQL queries:\n" f"{SCHEMA_INFO}")
    )

    for _ in range(max_turns):
        response = client.messages.create(
            model=model,
            max_tokens=16000,
            output_config={"effort": "medium"},
            system=generation_system_prompt,
            tools=ANTHROPIC_TOOLS,
            messages=messages,
            cache_control={"type": "ephemeral"},
        )
        if response.stop_reason in ("refusal", "max_tokens"):
            return None

        messages.append({"role": "assistant", "content": response.content})
        text = "".join(b.text for b in response.content if b.type == "text")
        tool_uses = [b for b in response.content if b.type == "tool_use"]

        if response.stop_reason != "tool_use":
            qwen_training_messages.append({"role": "assistant", "content": text})
            return qwen_training_messages

        qwen_training_messages.append(
            {
                "role": "assistant",
                "content": text,
                "tool_calls": [
                    {
                        "type": "function",
                        "function": {
                            "name": b.name,
                            "arguments": json.dumps(b.input, ensure_ascii=False),
                        },
                    }
                    for b in tool_uses
                ],
            }
        )

        tool_results = []
        for b in tool_uses:
            output, is_error = call_tool(b.name, b.input)
            tool_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": b.id,
                    "content": output,
                    "is_error": is_error,
                }
            )
            qwen_training_messages.append({"role": "tool", "content": output})
        messages.append({"role": "user", "content": tool_results})

    return None


if __name__ == "__main__":
    model = "claude-haiku-5-5"
    n_answerable = 5
    n_unanswerable = 2
    max_turns = 10
    n_workers = 8  # conversations to run at once
    n_questions_per_batch = 25
    n_variables_per_batch = 5  # variables each batch of answerable questions must focus on
    out_file = Path("data/mcp-model/training-data/examples.jsonl")

    out_file.parent.mkdir(parents=True, exist_ok=True)

    answerable, unanswerable = generate_questions(
        n_answerable,
        n_unanswerable,
        model,
        n_questions_per_batch,
        n_variables_per_batch,
    )
    questions = [(q, True) for q in answerable] + [(q, False) for q in unanswerable]

    random.shuffle(questions)  # so a run that stops early still has a mix of both types
    n_kept = 0
    n_skipped = 0
    executor = ThreadPoolExecutor(n_workers)
    try:
        futures = {
            executor.submit(run_conversation, question, model, max_turns): (question, is_answerable)
            for question, is_answerable in questions
        }
        progress = tqdm(as_completed(futures), total=len(futures), desc="Conversations")
        for future in progress:
            question, is_answerable = futures[future]
            try:
                conversation = future.result()
            except anthropic.APIError as e:
                tqdm.write(f"Skipping '{question}', API error: {e}")
                conversation = None

            if conversation is not None:
                example = {
                    "messages": conversation,
                    "tools": QWEN_TOOLS,
                    "answerable": is_answerable,
                }
                # Write as we go, so progress is kept if the run stops early
                with open(out_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(example, ensure_ascii=False) + "\n")
                n_kept += 1
            else:
                n_skipped += 1
            progress.set_postfix(kept=n_kept, skipped=n_skipped)
    finally:
        executor.shutdown(cancel_futures=True)  # don't start the remaining questions if stopped early
        print(f"Kept {n_kept}/{len(questions)} conversations")
