import os
import subprocess
import sys
import time
import json
import logging
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Tuple, Optional, Dict, Any
import argparse

# ==========================
# CONFIGURATION
# ==========================
MAGENTO_CODE_PATH = Path("code/app/code")
OUTPUT_FILE = Path("magento_review.md")
PROGRESS_FILE = Path("magento_review_progress.json")
CURSOR_CMD = "cursor-agent"
CHUNK_SIZE = 6000  # chars per chunk
MAX_WORKERS = 3  # Number of parallel reviews
RETRY_ATTEMPTS = 2  # Retries for failed cursor-agent calls
REVIEW_TIMEOUT = 60  # Timeout for each review in seconds

# File patterns to exclude from review
EXCLUDE_PATTERNS = [
    "*/Test/*",
    "*/tests/*", 
    "*Test.php",
    "*/vendor/*",
    "*/generated/*"
]

# File extensions to include
INCLUDE_EXTENSIONS = [".php"]

# Concise issue-focused review prompt
PROMPT_TEMPLATE = """
STRICT INSTRUCTIONS: You MUST respond ONLY in the specified format. Do NOT include any other text, explanations, or commentary.

Analyze this Magento 2 code for issues. For each issue, use EXACTLY this format:

**[Issue General Type]**
  **[Issue Priority]**
  **[Issue Subtype]**
  Location: {file_path}:line_number
  ```php
  [code snippet with issue]
  ```
  Issue: [brief fix description]

Issue General Types: Security, Performance, Architecture, Code Quality, Maintainability
Issue Priorities: Critical, High, Medium, Low

If NO issues found, respond with ONLY: "No issues found in this code chunk."

Do NOT include:
- Any introduction text
- Any analysis explanation  
- Any "I'll analyze" statements
- Any verbose commentary
- Any conclusion paragraphs

Code to analyze:
{code_chunk}
"""

# ==========================
# HELPERS
# ==========================
def setup_logging(verbose: bool = False) -> logging.Logger:
    """Setup logging configuration"""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format='%(asctime)s - %(levelname)s - %(message)s',
        datefmt='%H:%M:%S'
    )
    return logging.getLogger(__name__)

def validate_cursor_agent() -> bool:
    """Validate that cursor-agent is available"""
    try:
        result = subprocess.run([CURSOR_CMD, "--version"], 
                              capture_output=True, text=True, timeout=10)
        return result.returncode == 0
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        return False

def should_exclude_file(file_path: Path) -> bool:
    """Check if file should be excluded based on patterns"""
    file_str = str(file_path)
    for pattern in EXCLUDE_PATTERNS:
        if file_path.match(pattern):
            return True
    return False

def get_reviewable_files(module_path: Path) -> List[Path]:
    """Get all files that should be reviewed"""
    files = []
    for ext in INCLUDE_EXTENSIONS:
        pattern = f"**/*{ext}"
        for file_path in module_path.rglob(pattern):
            if file_path.is_file() and not should_exclude_file(file_path):
                files.append(file_path)
    return sorted(files)

def chunk_text(text: str, size: int) -> List[str]:
    """Split text into chunks of specified size"""
    return [text[i:i+size] for i in range(0, len(text), size)]

def load_progress() -> Dict[str, Any]:
    """Load progress from file"""
    if PROGRESS_FILE.exists():
        try:
            with open(PROGRESS_FILE, 'r') as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    return {"completed_modules": [], "start_time": time.time()}

def save_progress(progress: Dict[str, Any]) -> None:
    """Save progress to file"""
    try:
        with open(PROGRESS_FILE, 'w') as f:
            json.dump(progress, f, indent=2)
    except IOError as e:
        logging.warning(f"Could not save progress: {e}")

def estimate_time_remaining(progress: Dict[str, Any], total_modules: int) -> str:
    """Estimate time remaining based on current progress"""
    completed = len(progress["completed_modules"])
    if completed == 0:
        return "Unknown"
    
    elapsed = time.time() - progress["start_time"]
    avg_time_per_module = elapsed / completed
    remaining_modules = total_modules - completed
    remaining_seconds = avg_time_per_module * remaining_modules
    
    if remaining_seconds < 60:
        return f"{int(remaining_seconds)}s"
    elif remaining_seconds < 3600:
        return f"{int(remaining_seconds / 60)}m"
    else:
        hours = int(remaining_seconds / 3600)
        minutes = int((remaining_seconds % 3600) / 60)
        return f"{hours}h {minutes}m"

def clean_verbose_text(text: str) -> str:
    """Remove any remaining verbose commentary from cursor response"""
    # Lines that indicate verbose commentary that should be removed
    verbose_indicators = [
        "I'll analyze",
        "Let me check",
        "Based on the code",
        "Based on the provided code",
        "Let me examine",
        "I'll perform",
        "Looking at this",
        "Analyzing the",
        "Let me search",
        "Based on your query",
        "I'll review",
        "This registration file follows",
        "This is a standard", 
        "The code follows",
        "No security vulnerabilities, performance issues",
        "Uses strict types declaration",
        "Properly imports the ComponentRegistrar",
        "I can analyze it",
        "snippet, I can analyze",
        "it directly:"
    ]
    
    lines = text.split('\n')
    cleaned_lines = []
    skip_mode = False
    
    for line in lines:
        # Check if this line contains verbose commentary
        is_verbose = any(indicator in line for indicator in verbose_indicators)
        
        # If we find a proper issue format, stop skipping
        if line.strip().startswith('**') and any(word in line for word in ['Security', 'Performance', 'Architecture', 'Code Quality', 'Maintainability']):
            skip_mode = False
            
        # Skip verbose lines
        if is_verbose:
            skip_mode = True
            continue
            
        # Skip lines in verbose mode unless they're structured issues
        if skip_mode and not (line.strip().startswith('**') or line.strip().startswith('Location:') or 
                             line.strip().startswith('```') or line.strip().startswith('Issue:') or
                             line.strip() == "No issues found in this code chunk."):
            continue
            
        skip_mode = False
        cleaned_lines.append(line)
    
    # Join lines and normalize spacing/formatting issues
    result = '\n'.join(cleaned_lines).strip()
    
    # Fix common formatting issues
    result = result.replace('**[Code Quality]**', '**Code Quality**')
    result = result.replace('**[Architecture]**', '**Architecture**')
    result = result.replace('**[Security]**', '**Security**')
    result = result.replace('**[Performance]**', '**Performance**')
    result = result.replace('**[Maintainability]**', '**Maintainability**')
    result = result.replace('**[Critical]**', '**Critical**')
    result = result.replace('**[High]**', '**High**')
    result = result.replace('**[Medium]**', '**Medium**')
    result = result.replace('**[Low]**', '**Low**')
    result = result.replace('CodeQuality', 'Code Quality')
    
    # Fix spacing issues
    result = result.replace('extendsAbstractCollection', 'extends AbstractCollection')
    result = result.replace('ProductTagextends', 'ProductTag extends')
    result = result.replace('  ```', '```')  # Fix extra spaces before code blocks
    result = result.replace('  Issue:', 'Issue:')  # Fix spacing before Issue:
    
    return result

def parse_cursor_response(raw_output: str) -> str:
    """Parse cursor-agent JSON streaming response and extract clean review content"""
    if not raw_output.strip():
        return "No response received from cursor-agent."
    
    lines = raw_output.strip().split('\n')
    review_content = []
    json_lines_found = 0
    
    for line in lines:
        if not line.strip():
            continue
            
        try:
            # Parse JSON line
            data = json.loads(line)
            json_lines_found += 1
            
            # Skip system messages and tool calls
            if data.get('type') in ['system', 'tool_call']:
                continue
                
            # Extract assistant message content
            if (data.get('type') == 'assistant' and 
                'message' in data and 
                'content' in data['message']):
                
                content_items = data['message']['content']
                if isinstance(content_items, list):
                    for item in content_items:
                        if item.get('type') == 'text' and 'text' in item:
                            text_content = item['text']
                            # Skip empty or whitespace-only fragments
                            if text_content and text_content.strip():
                                review_content.append(text_content)
                            
        except json.JSONDecodeError:
            # If line is not JSON, it might be plain text output
            # This handles cases where cursor-agent returns plain text
            if not line.startswith('{') and len(line) > 5:  # Skip very short non-JSON lines
                review_content.append(line)
            continue
        except Exception as e:
            logging.debug(f"Error parsing cursor response line: {e}")
            continue
    
    # Combine all text fragments
    combined_text = ''.join(review_content)
    
    # Log some debug info
    logging.debug(f"Parsed {json_lines_found} JSON lines, extracted {len(review_content)} text fragments")
    
    # Clean up the text
    if not combined_text.strip():
        if json_lines_found > 0:
            return "Error: Cursor-agent responded with JSON but no readable review content was found."
        else:
            return "Error: No readable content in cursor-agent response."
    
    # Basic validation - ensure we have substantial content
    clean_text = combined_text.strip()
    
    # Allow short responses if they're the expected "No issues found" message
    if len(clean_text) < 50 and "No issues found" not in clean_text:
        return f"Warning: Short response received: {clean_text}"
    
    # Check if this looks like a proper review (should contain the new issue format)
    review_indicators = ['**Security**', '**Performance**', '**Architecture**', '**Code Quality**', '**Maintainability**', 
                        '**Critical**', '**High**', '**Medium**', '**Low**', 'Location:', 'Issue:', 'No issues found']
    has_structure = any(indicator in clean_text for indicator in review_indicators)
    
    if not has_structure and len(clean_text) > 100:
        logging.warning("Response doesn't appear to contain structured issue format")
    
    # Apply additional cleaning to remove verbose commentary
    final_text = clean_verbose_text(clean_text)
    
    return final_text

def run_cursor_review(module_name: str, file_path: Path, code_chunk: str, 
                     test_mode: bool = False, fake_mode: bool = False) -> str:
    """Run cursor-agent with retry logic and better error handling"""
    if test_mode:
        time.sleep(0.1)  # Simulate processing time
        return f"[TEST MODE] Simulated review for {module_name}/{file_path.name}, chunk length {len(code_chunk)}"

    if fake_mode:
        time.sleep(0.5)  # Simulate processing time
        
        # Generate different fake issues based on file type to demonstrate format
        if 'registration.php' in str(file_path):
            return "No issues found in this code chunk."
        elif 'Model' in str(file_path) and 'ProductTag.php' in str(file_path):
            return f"""**Code Quality**
  **High**
  **Missing Type Hints**
  Location: {file_path}:15
  ```php
  protected function _construct()
  ```
  Issue: Add return type `: void` to follow PSR-12 standards.

**Architecture**
  **Medium**
  **Missing Service Contract**
  Location: {file_path}:8
  ```php
  class ProductTag extends AbstractModel
  ```
  Issue: Implement data interface for better API consistency.
"""
        elif 'Collection.php' in str(file_path):
            return f"""**Performance**
  **Medium**
  **Missing Index Usage**
  Location: {file_path}:25
  ```php
  $this->addFieldToFilter('status', 1);
  ```
  Issue: Add database index on status field for better query performance.
"""
        else:
            return "No issues found in this code chunk."

    # Real mode (uses cursor-agent with retries)
    prompt = PROMPT_TEMPLATE.format(
        module_name=module_name,
        file_path=file_path,
        code_chunk=code_chunk
    )
    
    for attempt in range(RETRY_ATTEMPTS + 1):
        try:
            result = subprocess.run(
                [CURSOR_CMD, "chat"],
                input=prompt,
                capture_output=True,
                text=True,
                timeout=REVIEW_TIMEOUT,
                check=True
            )
            
            # Parse and clean the cursor-agent response
            raw_output = result.stdout.strip()
            clean_review = parse_cursor_response(raw_output)
            
            return clean_review
            
        except subprocess.TimeoutExpired:
            if attempt < RETRY_ATTEMPTS:
                logging.warning(f"Timeout on {file_path.name} (attempt {attempt + 1}), retrying...")
                time.sleep(2)
                continue
            return f"Error: Review timed out after {REVIEW_TIMEOUT}s for {module_name}/{file_path.name}"
        except subprocess.CalledProcessError as e:
            if attempt < RETRY_ATTEMPTS:
                logging.warning(f"Error reviewing {file_path.name} (attempt {attempt + 1}): {e.stderr}")
                time.sleep(2)
                continue
            return f"Error reviewing {module_name}/{file_path.name}: {e.stderr or 'Unknown error'}"
        except Exception as e:
            if attempt < RETRY_ATTEMPTS:
                logging.warning(f"Unexpected error on {file_path.name} (attempt {attempt + 1}): {e}")
                time.sleep(2)
                continue
            return f"Unexpected error reviewing {module_name}/{file_path.name}: {e}"

def review_file_chunk(args: Tuple[str, Path, str, bool, bool]) -> Tuple[str, str]:
    """Wrapper function for parallel processing"""
    module_name, file_path, chunk, test_mode, fake_mode = args
    result = run_cursor_review(module_name, file_path, chunk, test_mode, fake_mode)
    return file_path.name, result

def get_review_summary(output_file: Path) -> Dict[str, int]:
    """Generate summary statistics from review output"""
    if not output_file.exists():
        return {}
    
    try:
        content = output_file.read_text(encoding="utf-8")
        
        # Count different issue types in new format
        critical_count = content.count("**Critical**")
        high_count = content.count("**High**") 
        medium_count = content.count("**Medium**")
        low_count = content.count("**Low**")
        
        # Count general issue types
        security_count = content.count("**Security**")
        performance_count = content.count("**Performance**")
        architecture_count = content.count("**Architecture**")
        code_quality_count = content.count("**Code Quality**")
        maintainability_count = content.count("**Maintainability**")
        
        return {
            "total_modules": content.count("# Module "),
            "total_issues": critical_count + high_count + medium_count + low_count,
            "critical_issues": critical_count,
            "high_issues": high_count,
            "medium_issues": medium_count,
            "low_issues": low_count,
            "security_issues": security_count,
            "performance_issues": performance_count,
            "architecture_issues": architecture_count,
            "code_quality_issues": code_quality_count,
            "maintainability_issues": maintainability_count,
            "no_issues_chunks": content.count("No issues found in this code chunk.")
        }
    except Exception:
        return {}


# ==========================
# MAIN
# ==========================
def main():
    parser = argparse.ArgumentParser(
        description="Deep code review of Magento 2 modules using cursor-agent",
        epilog="""
Examples:
  python3 review.py --list-modules              # List all available modules
  python3 review.py --fake                      # Quick test with fake reviews
  python3 review.py --module Pg_ProductTags     # Review single module
  python3 review.py --modules Pg_Core Pg_Utils  # Review multiple modules
  python3 review.py --dry-run                   # Preview what would be reviewed
  python3 review.py --resume --verbose          # Resume interrupted session
  python3 review.py --force-clean --module Pg_ProductTags # Clean re-review of module
  python3 review.py --parallel 5 --max-chunks 2 # 5 workers, max 2 chunks per file
  python3 review.py --module Pg_ProductTags --append # Add module to existing report
  python3 review.py --module Pg_Core --force-clean --append # Clean progress, append results
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--test", action="store_true", 
                       help="Run in test mode (no real cursor-agent calls)")
    parser.add_argument("--fake", action="store_true", 
                       help="Run in fake mode (generate synthetic reviews)")
    parser.add_argument("--module", type=str, 
                       help="Review a specific module (Vendor_Module format, e.g., Pg_ProductTags)")
    parser.add_argument("--modules", nargs="*", 
                       help="Optional list of modules to review (Vendor_Module)")
    parser.add_argument("--max-chunks", type=int, default=None, 
                       help="Max number of chunks per file")
    parser.add_argument("--parallel", type=int, default=MAX_WORKERS, 
                       help=f"Number of parallel workers (default: {MAX_WORKERS})")
    parser.add_argument("--resume", action="store_true", 
                       help="Resume from previous session")
    parser.add_argument("--clean", action="store_true", 
                       help="Clean start (remove progress and output files)")
    parser.add_argument("--verbose", "-v", action="store_true", 
                       help="Enable verbose logging")
    parser.add_argument("--dry-run", action="store_true", 
                       help="Show what would be reviewed without doing it")
    parser.add_argument("--list-modules", action="store_true", 
                       help="List all available modules and exit")
    parser.add_argument("--force-clean", action="store_true", 
                       help="Force regeneration with clean output (removes existing output file)")
    parser.add_argument("--append", action="store_true", 
                       help="Append results to existing output file instead of overwriting")
    
    args = parser.parse_args()

    # Validate mutually exclusive options
    if args.module and args.modules:
        parser.error("Cannot use --module and --modules together. Use --module for single module or --modules for multiple.")
    
    if args.append and args.clean:
        parser.error("Cannot use --append and --clean together. --clean removes all files, --append adds to existing file.")
    
    # Setup logging
    logger = setup_logging(args.verbose)
    
    # List modules and exit if requested
    if args.list_modules:
        if not MAGENTO_CODE_PATH.exists():
            print(f"❌ Magento code path not found: {MAGENTO_CODE_PATH}")
            sys.exit(1)
        
        print("📋 Available Magento 2 modules:")
        module_dirs = [
            (vendor_dir, module_dir)
            for vendor_dir in MAGENTO_CODE_PATH.iterdir() if vendor_dir.is_dir()
            for module_dir in vendor_dir.iterdir() if module_dir.is_dir()
        ]
        
        # Group by vendor for better readability
        vendors = {}
        for vendor_dir, module_dir in module_dirs:
            vendor_name = vendor_dir.name
            if vendor_name not in vendors:
                vendors[vendor_name] = []
            vendors[vendor_name].append(module_dir.name)
        
        for vendor in sorted(vendors.keys()):
            print(f"\n{vendor}:")
            for module in sorted(vendors[vendor]):
                module_path = MAGENTO_CODE_PATH / vendor / module
                files = get_reviewable_files(module_path)
                print(f"  • {vendor}_{module} ({len(files)} files)")
        
        print(f"\nTotal: {len(module_dirs)} modules")
        print("\nUsage examples:")
        print("  python3 review.py --module Pg_ProductTags")
        print("  python3 review.py --modules Pg_Core Mageants_ProductAttachment")
        return
    
    # Clean start if requested
    if args.clean:
        for file in [OUTPUT_FILE, PROGRESS_FILE]:
            if file.exists():
                file.unlink()
                logger.info(f"Removed {file}")
    
    # Force clean output if requested (but preserve when appending)
    if args.force_clean and OUTPUT_FILE.exists() and not args.append:
        OUTPUT_FILE.unlink()
        logger.info(f"Removed existing output file for clean regeneration: {OUTPUT_FILE}")
    elif args.force_clean and args.append:
        logger.info(f"Force clean with append mode: preserving existing output file {OUTPUT_FILE}")
    
    # Validate cursor-agent unless in test/fake mode
    if not (args.test or args.fake):
        logger.info("Validating cursor-agent availability...")
        if not validate_cursor_agent():
            logger.error(f"❌ {CURSOR_CMD} is not available or not working. Use --test or --fake mode for testing.")
            sys.exit(1)
        logger.info("✅ cursor-agent is available")
    
    # Load or initialize progress
    progress = load_progress() if args.resume else {"completed_modules": [], "start_time": time.time()}
    
    # Get module directories
    if not MAGENTO_CODE_PATH.exists():
        logger.error(f"❌ Magento code path not found: {MAGENTO_CODE_PATH}")
        sys.exit(1)

    module_dirs = [
        (vendor_dir, module_dir)
        for vendor_dir in MAGENTO_CODE_PATH.iterdir() if vendor_dir.is_dir()
        for module_dir in vendor_dir.iterdir() if module_dir.is_dir()
    ]
    
    # Filter modules
    if args.module:
        # Single module specified
        module_dirs = [
            (vendor_dir, module_dir) for vendor_dir, module_dir in module_dirs
            if f"{vendor_dir.name}_{module_dir.name}" == args.module
        ]
        if not module_dirs:
            logger.error(f"❌ Module '{args.module}' not found. Available modules:")
            all_modules = [
                f"{vendor_dir.name}_{module_dir.name}"
                for vendor_dir in MAGENTO_CODE_PATH.iterdir() if vendor_dir.is_dir()
                for module_dir in vendor_dir.iterdir() if module_dir.is_dir()
            ]
            for module in sorted(all_modules):
                logger.error(f"   • {module}")
            sys.exit(1)
    elif args.modules:
        # Multiple modules specified
        module_dirs = [
            (vendor_dir, module_dir) for vendor_dir, module_dir in module_dirs
            if f"{vendor_dir.name}_{module_dir.name}" in args.modules
        ]
        if not module_dirs:
            logger.error(f"❌ No specified modules found. Check module names.")
            sys.exit(1)
    
    # Filter out already completed modules if resuming
    if args.resume:
        module_dirs = [
            (vendor_dir, module_dir) for vendor_dir, module_dir in module_dirs
            if f"{vendor_dir.name}_{module_dir.name}" not in progress["completed_modules"]
    ]

    total_modules = len(module_dirs)
    logger.info(f"Found {total_modules} modules to review")

    if args.dry_run:
        print("📋 Modules to be reviewed:")
        for vendor_dir, module_dir in module_dirs:
            module_name = f"{vendor_dir.name}_{module_dir.name}"
            files = get_reviewable_files(module_dir)
            print(f"  • {module_name} ({len(files)} files)")
        return
    
    if total_modules == 0:
        logger.info("✅ No modules to review")
        return
    
    # Initialize output file
    if not args.append and (not args.resume or not OUTPUT_FILE.exists()):
        with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
            f.write("# Magento 2 Code Review Report\n\n")
            f.write(f"Generated on: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n")
            f.write("---\n\n")
    elif args.append and OUTPUT_FILE.exists():
        logger.info(f"Appending to existing report file: {OUTPUT_FILE}")
    elif args.append and not OUTPUT_FILE.exists():
        # Create new file with headers if appending to non-existent file
        with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
            f.write("# Magento 2 Code Review Report\n\n")
            f.write(f"Generated on: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n")
            f.write("---\n\n")
        logger.info(f"Created new report file for appending: {OUTPUT_FILE}")
    
    start_time = time.time()
    processed_modules = 0
    
    try:
        with open(OUTPUT_FILE, "a", encoding="utf-8") as report:
            for vendor_dir, module_dir in module_dirs:
                module_name = f"{vendor_dir.name}_{module_dir.name}"
                processed_modules += 1
                
                # Progress tracking
                eta = estimate_time_remaining(progress, total_modules)
                logger.info(f"🔍 [{processed_modules}/{total_modules}] {module_name} (ETA: {eta})")
                
                reviewable_files = get_reviewable_files(module_dir)
                if not reviewable_files:
                    report.write(f"## {module_name}\n_No reviewable files found._\n\n---\n\n")
                    progress["completed_modules"].append(module_name)
                    continue

                report.write(f"# Module {module_name}\n\n")
                report.write(f"**Files reviewed:** {len(reviewable_files)}\n\n")

                # Process files (potentially in parallel)
                for php_file in reviewable_files:
                    try:
                        file_text = php_file.read_text(encoding="utf-8")
                    except Exception as e:
                        logger.warning(f"⚠️ Could not read {php_file}: {e}")
                        continue

                    chunks = chunk_text(file_text, CHUNK_SIZE)
                    if args.max_chunks:
                        chunks = chunks[:args.max_chunks]

                    # Prepare parallel tasks
                    tasks = [
                        (module_name, php_file, chunk, args.test, args.fake)
                        for chunk in chunks
                    ]

                    file_review = ""
                    if len(tasks) == 1 or args.parallel == 1:
                        # Sequential processing for single chunks or when parallel=1
                        for idx, task in enumerate(tasks):
                            logger.debug(f"   ↳ {php_file.name} (chunk {idx+1}/{len(chunks)})")
                            _, result = review_file_chunk(task)
                            file_review += result + "\n\n"
                    else:
                        # Parallel processing
                        logger.debug(f"   ↳ {php_file.name} ({len(chunks)} chunks, parallel)")
                        with ThreadPoolExecutor(max_workers=min(args.parallel, len(tasks))) as executor:
                            future_to_task = {executor.submit(review_file_chunk, task): task for task in tasks}
                            
                            for future in as_completed(future_to_task):
                                try:
                                    _, result = future.result()
                                    file_review += result + "\n\n"
                                except Exception as e:
                                    logger.error(f"Error in parallel review: {e}")
                    
                    # Write file review
                    relative_path = php_file.relative_to(module_dir)
                    report.write(f"## File: {relative_path}\n\n")
                    report.write(file_review)

                report.write("\n---\n\n")
                
                # Update progress
                progress["completed_modules"].append(module_name)
                save_progress(progress)
        
        # Generate summary
        elapsed_time = time.time() - start_time
        summary = get_review_summary(OUTPUT_FILE)
        
        logger.info(f"\n✅ Review complete!")
        logger.info(f"📊 Summary:")
        logger.info(f"   • Total time: {int(elapsed_time // 60)}m {int(elapsed_time % 60)}s")
        logger.info(f"   • Modules reviewed: {processed_modules}")
        if summary:
            logger.info(f"   • Total issues found: {summary.get('total_issues', 0)}")
            logger.info(f"   • Critical issues: {summary.get('critical_issues', 0)}")
            logger.info(f"   • High priority: {summary.get('high_issues', 0)}")
            logger.info(f"   • Medium priority: {summary.get('medium_issues', 0)}")
            logger.info(f"   • Low priority: {summary.get('low_issues', 0)}")
            if summary.get('security_issues', 0) > 0:
                logger.info(f"   • Security issues: {summary.get('security_issues', 0)}")
            if summary.get('performance_issues', 0) > 0:
                logger.info(f"   • Performance issues: {summary.get('performance_issues', 0)}")
            if summary.get('no_issues_chunks', 0) > 0:
                logger.info(f"   • Clean code chunks: {summary.get('no_issues_chunks', 0)}")
        logger.info(f"📄 Results saved to: {OUTPUT_FILE}")
        
        # Clean up progress file on successful completion
        if PROGRESS_FILE.exists():
            PROGRESS_FILE.unlink()
            
    except KeyboardInterrupt:
        logger.info("\n⏸️  Review interrupted. Use --resume to continue from where you left off.")
        save_progress(progress)
    except Exception as e:
        logger.error(f"❌ Unexpected error: {e}")
        save_progress(progress)
        sys.exit(1)

if __name__ == "__main__":
    main()
