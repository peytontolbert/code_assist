#!/usr/bin/env python3
"""Test script to create and run a task for updating docs."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

def main():
    repo = Path(__file__).parent.parent
    
    # Use the ai conda environment which has working torch
    ai_python = Path.home() / "miniconda3" / "envs" / "ai" / "bin" / "python"
    if not ai_python.exists():
        print(f"Error: AI conda environment not found at {ai_python}")
        return False
    
    # Verify torch works in ai env
    print("Verifying torch in ai environment...")
    check = subprocess.run(
        [str(ai_python), "-c", "import torch, transformers; print('OK')"],
        capture_output=True,
        text=True,
    )
    if check.returncode != 0:
        print(f"Error: torch/transformers not available in ai env: {check.stderr}")
        return False
    print("✓ Torch verified in ai environment")
    
    # Ensure repo is initialized (using ai env)
    print("Initializing repo (if needed)...")
    subprocess.run(
        [str(ai_python), "-m", "code_assist.cli", "init", "--repo", str(repo)],
        check=False,
    )
    
    # Create and run the task (task-create has --run by default, --wait to wait for completion)
    # Run from ai env so hf_local agent can use torch
    print("Creating and running task: 'ensure docs are updated'...")
    result = subprocess.run(
        [
            str(ai_python), "-m", "code_assist.cli", "task-create",
            "--repo", str(repo),
            "--objective", "ensure docs are updated",
            "--task-type", "chore",
            "--act-on-pass",
            "--wait",
            "--agent", "hf_local",  # Use real agent - will work because we're in ai env
        ],
        capture_output=True,
        text=True,
    )
    
    print(f"Exit code: {result.returncode}")
    print(f"Stdout:\n{result.stdout}")
    if result.stderr:
        print(f"Stderr:\n{result.stderr}")
    
    return result.returncode == 0

if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1)
