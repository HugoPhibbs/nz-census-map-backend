from peft import LoraConfig
import torch
from transformers import (
    AutoModelForCausalLM,
    AutoTokenizer,
    BitsAndBytesConfig,
)
from datasets import load_dataset
from trl import SFTConfig, SFTTrainer


def load_model(model_name: str):
    model = AutoModelForCausalLM.from_pretrained(
        model_name,
        quantization_config=BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=torch.bfloat16,
        ),
        device_map="auto",
    )
    tokenizer = AutoTokenizer.from_pretrained(model_name)
    return model, tokenizer


def save_model(model, save_dir, tokenizer):
    model.save_pretrained(save_dir)
    tokenizer.save_pretrained(save_dir)


def train_model(model, tokenizer, dataset, save_dir):
    lora_config = LoraConfig(
        r=16,
        lora_alpha=32,
        lora_dropout=0.05,
        target_modules="all-linear",
        task_type="CAUSAL_LM",
    )

    args = SFTConfig(
        output_dir=save_dir,
        num_train_epochs=3,
        per_device_train_batch_size=1,
        per_device_eval_batch_size=1,
        gradient_accumulation_steps=8,  # effective batch size = 8
        learning_rate=2e-4,
        lr_scheduler_type="cosine",
        bf16=True,
        gradient_checkpointing=True,  # recompute activations to save memory
        max_length=8196,
        logging_steps=1,  # print loss every optimizer step
        eval_strategy="epoch",
        save_strategy="epoch",  # checkpoint to save_dir/checkpoint-N after each epoch
        assistant_only_loss=True,  # only compute loss on assistant tokens
        report_to="trackio",
    )

    trainer = SFTTrainer(
        model=model,
        args=args,
        train_dataset=dataset["train"],
        eval_dataset=dataset["eval"],
        processing_class=tokenizer,
        peft_config=lora_config,  # SFTTrainer attaches the adapters and freezes the base
    )

    print(
        f"Train examples: {len(dataset['train'])}, eval examples: {len(dataset['eval'])}"
    )
    trainer.model.print_trainable_parameters()  # expect well under 1% trainable
    trainer.train()

    save_model(
        trainer.model, save_dir, tokenizer
    )  # saves the LoRA adapter, not the full model
    print(f"Saved adapter to {save_dir}")


def fits_in_context(example, tokenizer, max_tokens):
    text = tokenizer.apply_chat_template(
        example["messages"], tools=example["tools"], tokenize=False
    )
    return len(tokenizer(text)["input_ids"]) <= max_tokens


def get_training_dataset(eval_prop: int):
    dataset = load_dataset(
        "json", data_files="data/mcp-model/training-data/examples.jsonl", split="train"
    )
    n_eval = int(len(dataset) * eval_prop)
    split = dataset.train_test_split(test_size=n_eval, seed=42)
    dataset = dataset.filter(
        fits_in_context, fn_kwargs={"tokenizer": tokenizer, "max_tokens": MAX_TOKENS}
    )
    return {"train": split["train"], "eval": split["test"]}


def trim_tool_outputs(example, tokenizer, max_tool_tokens):
    for message in example["messages"]:
        if message["role"] == "tool":
            ids = tokenizer(message["content"])["input_ids"]
            if len(ids) > max_tool_tokens:
                message["content"] = (
                    tokenizer.decode(ids[:max_tool_tokens]) + "\n...[output truncated]"
                )
    return example


MAX_TOOL_TOKENS = 512
MAX_TOKENS = 8196

model_name = "Qwen/Qwen3-1.7B"
model, tokenizer = load_model(model_name)
SAVE_DIR = f"scripts/mcp-model/models/{model_name.replace('/', '-')}_4bit_lora"
dataset = get_training_dataset(eval_prop=0.1)
train_model(model, tokenizer, dataset, SAVE_DIR)
