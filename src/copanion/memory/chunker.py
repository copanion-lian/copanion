"""Text chunking utilities for memory system."""

import re
from dataclasses import dataclass
from typing import List, Optional

from loguru import logger


@dataclass
class TextChunk:
    """A chunk of text with metadata."""
    
    content: str
    index: int
    total_chunks: int
    start_char: int
    end_char: int
    
    def to_dict(self) -> dict:
        """Convert to dictionary."""
        return {
            "content": self.content,
            "index": self.index,
            "total_chunks": self.total_chunks,
            "start_char": self.start_char,
            "end_char": self.end_char,
        }


class TextChunker:
    """Split text into semantically meaningful chunks.
    
    Uses a hierarchical approach:
    1. Try to split by paragraphs
    2. If chunks are still too large, split by sentences
    3. If still too large, split by words with overlap
    """
    
    def __init__(
        self,
        max_chunk_size: int = 2000,
        min_chunk_size: int = 100,
        overlap_size: int = 100,
    ):
        """Initialize the chunker.
        
        Args:
            max_chunk_size: Maximum characters per chunk
            min_chunk_size: Minimum characters per chunk (avoid tiny chunks)
            overlap_size: Characters of overlap between chunks for context continuity
        """
        self.max_chunk_size = max_chunk_size
        self.min_chunk_size = min_chunk_size
        self.overlap_size = overlap_size
    
    def chunk(self, text: str) -> List[TextChunk]:
        """Split text into chunks.
        
        Args:
            text: Text to split
            
        Returns:
            List of TextChunk objects
        """
        # Handle empty or None text
        if not text:
            return [TextChunk(
                content="",
                index=0,
                total_chunks=1,
                start_char=0,
                end_char=0,
            )]
        
        if len(text) <= self.max_chunk_size:
            # No need to chunk
            return [TextChunk(
                content=text,
                index=0,
                total_chunks=1,
                start_char=0,
                end_char=len(text),
            )]
        
        # Try paragraph-based chunking first
        chunks = self._chunk_by_paragraphs(text)
        
        # If any chunk is still too large, split further by sentences
        final_chunks = []
        for chunk in chunks:
            if len(chunk) > self.max_chunk_size:
                final_chunks.extend(self._chunk_by_sentences(chunk))
            else:
                final_chunks.append(chunk)
        
        # If any chunk is still too large, use word-based splitting with overlap
        result_chunks = []
        for chunk in final_chunks:
            if len(chunk) > self.max_chunk_size:
                result_chunks.extend(self._chunk_by_words_with_overlap(chunk))
            else:
                result_chunks.append(chunk)
        
        # Merge very small chunks with neighbors
        merged_chunks = self._merge_small_chunks(result_chunks)
        
        # Handle edge case: if merging resulted in empty list
        if not merged_chunks:
            merged_chunks = [text[:self.max_chunk_size]]
        
        # Convert to TextChunk objects with metadata
        text_chunks = []
        current_pos = 0
        total = len(merged_chunks)
        
        for i, chunk_content in enumerate(merged_chunks):
            # Find actual position in original text (use first 50 chars or full content if shorter)
            search_str = chunk_content[:min(50, len(chunk_content))] if chunk_content else ""
            start = text.find(search_str, current_pos) if search_str else current_pos
            if start == -1:
                start = current_pos
            end = min(start + len(chunk_content), len(text))
            
            text_chunks.append(TextChunk(
                content=chunk_content,
                index=i,
                total_chunks=total,
                start_char=start,
                end_char=end,
            ))
            # Update current_pos, but ensure it doesn't go negative
            current_pos = max(0, start + len(chunk_content) - self.overlap_size)
        
        logger.debug(f"Split text ({len(text)} chars) into {len(text_chunks)} chunks")
        return text_chunks
    
    def _chunk_by_paragraphs(self, text: str) -> List[str]:
        """Split text by paragraphs (double newlines)."""
        # Split by double newlines or multiple newlines
        paragraphs = re.split(r'\n\s*\n', text)
        
        chunks = []
        current_chunk = ""
        
        for para in paragraphs:
            para = para.strip()
            if not para:
                continue
                
            if len(current_chunk) + len(para) + 2 <= self.max_chunk_size:
                if current_chunk:
                    current_chunk += "\n\n" + para
                else:
                    current_chunk = para
            else:
                if current_chunk:
                    chunks.append(current_chunk)
                current_chunk = para
        
        if current_chunk:
            chunks.append(current_chunk)
        
        return chunks if chunks else [text]
    
    def _chunk_by_sentences(self, text: str) -> List[str]:
        """Split text by sentences."""
        # Split by sentence-ending punctuation followed by space
        sentences = re.split(r'(?<=[.!?])\s+', text)
        
        chunks = []
        current_chunk = ""
        
        for sentence in sentences:
            sentence = sentence.strip()
            if not sentence:
                continue
            
            if len(current_chunk) + len(sentence) + 1 <= self.max_chunk_size:
                if current_chunk:
                    current_chunk += " " + sentence
                else:
                    current_chunk = sentence
            else:
                if current_chunk:
                    chunks.append(current_chunk)
                current_chunk = sentence
        
        if current_chunk:
            chunks.append(current_chunk)
        
        return chunks if chunks else [text]
    
    def _chunk_by_words_with_overlap(self, text: str) -> List[str]:
        """Split text by words with overlap for context continuity."""
        if not text:
            return []
            
        words = text.split()
        if not words:
            return [text] if text else []
            
        chunks = []
        
        current_chunk_words = []
        current_length = 0
        
        for word in words:
            word_len = len(word) + 1  # +1 for space
            
            if current_length + word_len > self.max_chunk_size and current_chunk_words:
                # Save current chunk
                chunks.append(" ".join(current_chunk_words))
                
                # Start new chunk with overlap (keep last few words)
                overlap_words = []
                overlap_len = 0
                for w in reversed(current_chunk_words):
                    if overlap_len + len(w) + 1 > self.overlap_size:
                        break
                    overlap_words.insert(0, w)
                    overlap_len += len(w) + 1
                
                current_chunk_words = overlap_words
                current_length = overlap_len
            
            current_chunk_words.append(word)
            current_length += word_len
        
        if current_chunk_words:
            chunks.append(" ".join(current_chunk_words))
        
        return chunks if chunks else [text]
    
    def _merge_small_chunks(self, chunks: List[str]) -> List[str]:
        """Merge chunks that are too small with their neighbors."""
        if len(chunks) <= 1:
            return chunks
        
        merged = []
        current = chunks[0]
        
        for i in range(1, len(chunks)):
            if len(current) < self.min_chunk_size:
                # Merge with next chunk if combined size is acceptable
                if len(current) + len(chunks[i]) + 2 <= self.max_chunk_size:
                    current = current + "\n\n" + chunks[i]
                else:
                    merged.append(current)
                    current = chunks[i]
            else:
                merged.append(current)
                current = chunks[i]
        
        if current:
            merged.append(current)
        
        return merged


def summarize_for_memory(
    text: str,
    max_length: int = 500,
    preserve_key_info: bool = True,
) -> str:
    """Create a memory-friendly summary of text.
    
    This is a simple extractive summarization that preserves key information.
    For better results, consider using LLM-based summarization.
    
    Args:
        text: Text to summarize
        max_length: Maximum length of summary
        preserve_key_info: Try to preserve key information patterns
        
    Returns:
        Summarized text
    """
    if len(text) <= max_length:
        return text
    
    # Split into sentences
    sentences = re.split(r'(?<=[.!?])\s+', text)
    
    if not sentences:
        return text[:max_length]
    
    # Score sentences based on importance heuristics
    scored_sentences = []
    for i, sentence in enumerate(sentences):
        score = 0
        
        # First and last sentences are often important
        if i == 0:
            score += 3
        if i == len(sentences) - 1:
            score += 2
        
        # Sentences with key patterns
        if preserve_key_info:
            # Contains numbers/data
            if re.search(r'\d+', sentence):
                score += 1
            # Contains key action words
            if re.search(r'(result|success|fail|error|complete|found|create|delete|important)', 
                        sentence, re.IGNORECASE):
                score += 2
            # Contains specific entities (capitalized words)
            if re.search(r'[A-Z][a-z]+', sentence):
                score += 1
        
        scored_sentences.append((score, i, sentence))
    
    # Sort by score (descending) then by position (ascending for tie-breaking)
    scored_sentences.sort(key=lambda x: (-x[0], x[1]))
    
    # Select sentences until we hit the max length
    selected = []
    current_length = 0
    
    for score, idx, sentence in scored_sentences:
        if current_length + len(sentence) + 1 <= max_length:
            selected.append((idx, sentence))
            current_length += len(sentence) + 1
    
    # Sort by original position to maintain coherence
    selected.sort(key=lambda x: x[0])
    
    summary = " ".join(s for _, s in selected)
    
    # If still too long, truncate with ellipsis
    if len(summary) > max_length:
        summary = summary[:max_length - 3] + "..."
    
    return summary
