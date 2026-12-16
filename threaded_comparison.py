#!/usr/bin/env python3

"""
forked from
https://github.com/dmcp718/fs-folder-sizes/tree/main

Folder Size Scanner - A high-performance directory size analyzer

Usage:
    ./folder_sizes.py --remote_root /path/to/scan [options]

Options:
    --remote_root PATH   Root directory path to scan (required)
    --local_root PATH  Local directory path to compare to the rootdir
    --workers N      Number of scanner threads (default: 40)

Examples:
    # Basic comparison
    ./folder_sizes.py --remote_root /data

    # Scan with custom output file
    ./folder_sizes.py --remote_root /data --local_root sizes.csv

    # Use 16 worker threads
    ./folder_sizes.py --remote_root /data --workers 16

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

    def update(self, files=0, dirs=0):
        self.files += files
        self.dirs += dirs

class FolderScanner:
    def __init__(self, dbx:dropbox.Dropbox, remote_root: str, local_root:str, max_workers: int = None):
        self._dbx = dbx
        self.remote_root = remote_root
        self.local_root = local_root
        self.mismatches = []
        self.empty_folders = []
        self.max_workers = max_workers if max_workers is not None else os.cpu_count()*5
        self.stats = ScanStats()
        self._stats_lock = threading.Lock()
        self.work_queue = Queue()
        self.processed_dirs = set()
        self._running = threading.Event()

    def local_path(self, 
        remote_path:str
    )->str:
        # Replace the top parent folder only because of a known Dropbox metadata case inconsistency issue in subfolders:
        # https://community.dropbox.com/en/discussion/260043/case-sensitivity-of-path-display-with-renamed-parent-folder/p1
        local_folderpath = remote_path.replace(self.remote_root, self.local_root)
        local_folderpath = local_folderpath.replace("/", os.sep)   
        return local_folderpath

    def process_file(
        self, 
        entry:dropbox.files.FileMetadata
    )->None:
        try:
            local_filepath = self.local_path(entry.path_display)
            if os.path.exists(local_filepath):
                if os.path.getsize(local_filepath) != entry.size:
                    self.mismatches.append(entry.path_display)
                else:
                    with open(local_filepath, "rb") as fb:
                        filebytes = fb.read()
                        if entry.content_hash != content_hash.content_hash(filebytes):
                            self.mismatches.append(entry.path_display)
            else:
                print(f"Cannot find {local_filepath}")
                self.mismatches.append(entry.path_display)
        except Exception as e:
            print(f"Error comparing '{entry.path_display}' to '{local_filepath}': {e}")
            raise
    
    def _process_directory(self) -> None:
        """Worker function to process directories from the queue."""
        local_counter = BatchCounter()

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
                all_entries = []
                result = self._dbx.files_list_folder(remote_folder)
                if len(result.entries) == 0:
                    self.empty_folders.append(remote_folder)
                else:
                    all_entries.extend(result.entries)
                    while result.has_more:
                        result = self._dbx.files_list_folder_continue(result.cursor)
                        all_entries.extend(result.entries)
                for entry in all_entries:
                    if isinstance(entry, dropbox.files.FolderMetadata):
                       subdirs.append(entry.path_display)
                    else:
                        self.process_file(entry)
                        local_counter.update(files=1)
                        # Process directories
                    with self._stats_lock:
                        for subdir in subdirs:
                            if subdir not in self.processed_dirs:
                                self.work_queue.put(subdir)
                                self.processed_dirs.add(subdir)
                                local_counter.update(dirs=1)

                    # Update stats every 2000 files
                    if local_counter.files >= 2000:
                        with self._stats_lock:
                            self.stats.total_files += local_counter.files
                            self.stats.total_dirs += local_counter.dirs
                        local_counter = BatchCounter()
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

        except Exception as e:
            print(f"\nError during scan: {e}")
        finally:
            self.stats.end_time = time.time()

def main():
    parser = argparse.ArgumentParser(
        description='High-performance directory size scanner',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    # Basic scan
    ./folder_sizes.py --remote_root '/MPEC/MPEC Model Proj/Healey/Exciting Project' --local_root 'Y:\\Healey\\Exciting Project'

    # Scan with 16 workers
    ./folder_sizes.py --remote_root '/MPEC/MPEC Model Proj/Healey/Exciting Project' --local_root 'Y:\\Healey\\Exciting Project' --workers 16
        """)
    
    parser.add_argument('--remote_root', required=True, 
                       help='Remote Dropbox folder to scan (e.g., /MPEC/MPEC Model Proj/Healey/Exciting Project)')
    parser.add_argument('--local_root', required=True,
                       help='Local folder to compare to Dropbox (e.g., Y:\\Healey\\Exciting Project)')
    parser.add_argument('--workers', type=int, default=40,
                       help='Number of worker threads (default: 40)')
    args = parser.parse_args()

    dbx = create_dropbox_client()
    scanner = FolderScanner(
        dbx,
        args.remote_root,
        args.local_root,
        max_workers=args.workers,
    )

    print("Dropbox folder name:", scanner.remote_root)
    print("Local directory:", scanner.local_root)
    if not os.path.exists(scanner.local_root):
        print(scanner.local_root, "does not exist on your filesystem")
        sys.exit(1)
    elif not os.path.isdir(scanner.local_root):
        print(scanner.local_root, "is not a folder on your filesystem")
        sys.exit(1)
    print(f"Start time: {time.ctime()}\nScanning Dropbox (this might take a while for large folders)...")
    
    try:
        scanner.scan()
        print(f"Finished comparing {scanner.stats.total_files} files in {scanner.remote_root} and {scanner.local_root}")
        print(f"Scan Time: {scanner.stats.duration:.2f} seconds")
        print(f"Scan Rate: {scanner.stats.scan_rate:.2f} entries/sec")
        with open(f"{os.path.basename(scanner.local_root)} Comparison.txt", "w", encoding="utf-8") as logfile:
            if len(scanner.mismatches) > 0:
                logfile.write("\n".join(scanner.mismatches))
                print(f"{len(scanner.mismatches)} differences were found. Differing paths have been printed to the comparison log.")
            else:
                print(f"Folder contents were reviewed and found identical.\nConfirmation has been printed in the comparison log.")
                logfile.write(f"{scanner.remote_root} matches {scanner.local_root}\n")
                logfile.write(f"Transfer confirmed at {time.ctime()}")
            if len(scanner.empty_folders) > 0:
                print(f"{len(scanner.empty_folders)} empty folders were not downloaded from Dropbox because they could cause confusion.")
                print_list = input("Would you like a list of the empty Dropbox folder paths in the logfile?")
                if print_list in ("Yes", "yes", "Y", "y"):
                    logfile.write("\nEmpty Dropbox folders (not downloaded):\n")
                    logfile.write("\n".join(scanner.empty_folders))
            
            print(f"\nComparison results written to: {args.local_root}")
    except KeyboardInterrupt:
        print("\nScan interrupted. Writing partial results...")
        if len(scanner.mismatches) > 0:
            print(f"{len(scanner.mismatches)} differences have been found so far. Printing them to the comparison log...")
            with open(f"{os.path.basename(scanner.local_root)} Comparison.txt", "w", encoding="utf-8") as logfile:
                logfile.write("\n".join(scanner.mismatches))
        else:
            print("No differences have been found so far.")
    finally:
        print("")
    dbx.close()

if __name__ == '__main__':
    main() 