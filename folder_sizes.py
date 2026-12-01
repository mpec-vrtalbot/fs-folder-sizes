#!/usr/bin/env python3

"""
forked from
https://github.com/dmcp718/fs-folder-sizes/tree/main

Folder Size Scanner - A high-performance directory size analyzer

Usage:
    ./folder_sizes.py --remote_root /path/to/scan [options]

Options:
    --remote_root PATH    Root directory path to scan (required)
    --output FILE        Output CSV file path (default: folder_sizes.csv)
    --workers N          Number of scanner threads (default: 8)

Examples:
    # Basic scan of a directory
    ./folder_sizes.py --remote_root /data

    # Scan with custom output file
    ./folder_sizes.py --remote_root /data --output sizes.csv

    # Include hidden files and use 16 worker threads
    ./folder_sizes.py --remote_root /data --include-hidden --workers 16

The scanner will:
    1. Recursively scan the specified directory
    2. Show progress during scan
    3. Generate a CSV report with folder sizes
    4. Print a summary of total files, directories, and sizes

Output CSV format:
    Folder Path, Size
    /,          1.23 TB
    /docs,      45.67 MB
    /images,    234.56 GB
"""

import os
import time
import argparse
from pathlib import Path
import csv
from dataclasses import dataclass
from typing import Dict, List, Set
import concurrent.futures
import threading
from queue import Queue, Empty
from collections import defaultdict
import sys
import dropbox
from dropbox_auth import create_dropbox_client
from dropbox import content_hash

@dataclass
class ScanStats:
    total_files: int = 0
    total_dirs: int = 0
    total_size: int = 0
    start_time: float = 0
    end_time: float = 0

    @property
    def duration(self) -> float:
        return self.end_time - self.start_time

    @property
    def scan_rate(self) -> float:
        total_entries = self.total_files + self.total_dirs
        return total_entries / self.duration if self.duration > 0 else 0

def human_readable_size(size_bytes: int) -> str:
    """Convert bytes to human readable string."""
    if size_bytes == 0:
        return "0.00 B"
    
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if size_bytes < 1024:
            return f"{size_bytes:.2f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.2f} PB"

class BatchCounter:
    def __init__(self):
        self.files = 0
        self.dirs = 0
        self.size = 0

    def update(self, files=0, dirs=0, size=0):
        self.files += files
        self.dirs += dirs
        self.size += size

class FolderScanner:
    def __init__(self, dbx:dropbox.Dropbox, remote_root: str, max_workers: int = None):
        self._dbx = dbx
        self.remote_root = remote_root
        self.max_workers = max_workers if max_workers is not None else min(32, (os.cpu_count() or 8) * 2)
        self.file_metadata = []
        self.stats = ScanStats()
        self.folder_sizes = defaultdict(int)
        self._stats_lock = threading.Lock()
        self.work_queue = Queue()
        self.processed_dirs = set()
        self._running = threading.Event()

    def _process_directory(self) -> None:
        """Worker function to process directories from the queue."""
        local_counter = BatchCounter()
        local_sizes = defaultdict(int)

        while self._running.is_set():
            try:
                remote_folder = self.work_queue.get_nowait()
            except Empty:
                if self.work_queue.empty():
                    time.sleep(0.05)  # Slightly longer sleep
                    if self.work_queue.empty():
                        break
                continue

            try:
                subdirs = []
                empty_dirs = []
                all_entries = []
                dir_size = 0
                result = self._dbx.files_list_folder(remote_folder)
                if len(result.entries) == 0:
                    empty_dirs.append(remote_folder)
                else:
                    all_entries.extend(result.entries)
                    while result.has_more:
                        result = self._dbx.files_list_folder_continue(result.cursor)
                        all_entries.extend(result.entries)
                for entry in all_entries:
                    if isinstance(entry, dropbox.files.FolderMetadata):
                       subdirs.append(entry.path_display)
                    else:
                        self.file_metadata.append(entry)
                        dir_size += entry.size
                        local_counter.update(files=1, size=entry.size)
                        # Process directories
                    with self._stats_lock:
                        for subdir in subdirs:
                            if subdir not in self.processed_dirs:
                                self.work_queue.put(subdir)
                                self.processed_dirs.add(subdir)
                                local_counter.update(dirs=1)

                    # Store directory size
                    local_sizes[remote_folder] = dir_size

                    # Update stats every 2000 files
                    if local_counter.files >= 2000:
                        with self._stats_lock:
                            self.stats.total_files += local_counter.files
                            self.stats.total_dirs += local_counter.dirs
                            self.stats.total_size += local_counter.size
                            for path, size in local_sizes.items():
                                self.folder_sizes[path] += size
                        local_counter = BatchCounter()
                        local_sizes.clear()
            except Exception as e:
                print(f"Error processing {remote_folder}: {e}")
                raise
            finally:
                self.work_queue.task_done()

        # Final update
        if local_counter.files > 0 or local_counter.dirs > 0:
            with self._stats_lock:
                self.stats.total_files += local_counter.files
                self.stats.total_dirs += local_counter.dirs
                self.stats.total_size += local_counter.size
                for path, size in local_sizes.items():
                    self.folder_sizes[path] += size

    def scan(self) -> None:
        """Perform parallel directory scanning."""
        try:
            self.stats.start_time = time.time()
            self._running.set()
            
            # Initialize queue with root directory
            self.work_queue.put(self.remote_root)
            self.processed_dirs.add(self.remote_root)
            
            # Start worker threads
            workers = []
            for _ in range(self.max_workers):
                worker = threading.Thread(target=self._process_directory)
                worker.daemon = True
                worker.start()
                workers.append(worker)

            # Monitor progress in main thread
            try:
                last_files = 0
                while any(w.is_alive() for w in workers):
                    current_files = self.stats.total_files
                    if current_files != last_files:
                        print(f"Processed {current_files:,} files...", end='\r', flush=True)
                        last_files = current_files
                    time.sleep(0.5)

            except KeyboardInterrupt:
                print("\nStopping scan gracefully (this may take a moment)...")
                self._running.clear()
                
                # Clear the queue to prevent workers from processing more items
                try:
                    while True:
                        self.work_queue.get_nowait()
                        self.work_queue.task_done()
                except Empty:
                    pass

                # Wait for workers to finish their current tasks
                for w in workers:
                    try:
                        w.join(timeout=1.0)
                    except:
                        pass

            finally:
                self._running.clear()
                
                # Give workers a chance to finish current tasks
                cleanup_timeout = time.time() + 2.0
                try:
                    while time.time() < cleanup_timeout:
                        if self.work_queue.empty() and not any(w.is_alive() for w in workers):
                            break
                        time.sleep(0.1)
                except:
                    pass

                # Clean up any remaining workers
                for w in workers:
                    try:
                        w.join(timeout=0.5)
                    except:
                        pass

            print("\nCalculating directory sizes...")
            # Calculate cumulative directory sizes
            try:
                for path in sorted(self.folder_sizes.keys(), key=len, reverse=True):
                    parent = str(Path(path).parent)
                    if parent in self.folder_sizes:
                        self.folder_sizes[parent] += self.folder_sizes[path]
            except:
                pass

        except Exception as e:
            print(f"\nError during scan: {e}")
        finally:
            self.stats.end_time = time.time()

    def write_folder_sizes_report(self, output_file: str) -> None:
        """Write folder sizes to CSV file."""
        with open(output_file, 'w', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(['Folder Path', 'Size'])
            
            # Get sorted items
            items = sorted(self.folder_sizes.items())
            
            # Write to CSV
            for path, size in items:
                rel_path = "/" if path == str(self.remote_root) else str(Path(path).relative_to(self.remote_root))
                writer.writerow([rel_path, human_readable_size(size)])

    def print_summary(self) -> None:
        """Print scan summary to console."""
        try:
            print("\nScan Summary:")
            print(f"Total Files: {self.stats.total_files:,}")
            print(f"Total Directories: {self.stats.total_dirs:,}")
            print(f"Total Size: {human_readable_size(self.stats.total_size)}")
            print(f"Scan Time: {self.stats.duration:.2f} seconds")
            print(f"Scan Rate: {self.stats.scan_rate:.2f} entries/sec")
        except:
            print("\nUnable to print complete summary")

def get_executable_dir():
    """Get the directory where the executable/script is located"""
    if getattr(sys, 'frozen', False):
        # Running as compiled executable
        return Path(sys.executable).parent
    else:
        # Running as script
        return Path(__file__).parent

def main():
    parser = argparse.ArgumentParser(
        description='High-performance directory size scanner',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    # Basic scan
    ./folder_sizes.py --remote_root /data

    # Include hidden files with 16 workers
    ./folder_sizes.py --remote_root /data  --workers 16
        """)
    
    parser.add_argument('--remote_root', required=True, 
                       help='Root path to scan')
    default_output = get_executable_dir() / 'folder_sizes.csv'
    parser.add_argument('--output', default=default_output,
                       help='Output CSV file path (default: folder_sizes.csv)')
    parser.add_argument('--workers', type=int, default=16,
                       help='Number of worker threads (default: 16)')
    args = parser.parse_args()

    dbx = create_dropbox_client()
    scanner = FolderScanner(
        dbx,
        args.remote_root,
        max_workers=args.workers,
    )

    print("\n")
    print(f"Scanning {args.remote_root}.\n Start time: {time.ctime()}")
    
    try:
        scanner.scan()
        scanner.print_summary()
        scanner.write_folder_sizes_report(args.output)
        print(f"\nFolder sizes report written to: {args.output}")
    except KeyboardInterrupt:
        print("\nScan interrupted. Writing partial results...")
        try:
            scanner.print_summary()
            scanner.write_folder_sizes_report(args.output)
            print(f"\nPartial results written to: {args.output}")
        except Exception as e:
            print(f"Error writing results: {e}")
    finally:
        print("")

if __name__ == '__main__':
    main() 