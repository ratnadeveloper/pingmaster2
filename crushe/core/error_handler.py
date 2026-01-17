import asyncio
import logging
import random
import time
from functools import wraps
from typing import Callable, Any, Optional, Dict

from pyrogram.errors import FloodWait, RPCError, BadRequest, Unauthorized, Forbidden
from pyrogram.errors.exceptions.flood_420 import FloodWait

logger = logging.getLogger(__name__)

# Configure more detailed logging for error tracking
logging.basicConfig(
    level=logging.INFO,
    format='[%(levelname)s/%(asctime)s] %(name)s: %(message)s',
)

# Set specific loggers to higher levels to reduce noise
logging.getLogger("pyrogram").setLevel(logging.WARNING)
logging.getLogger("pyrogram.session").setLevel(logging.ERROR)
logging.getLogger("pyrogram.connection").setLevel(logging.ERROR)


# Connection Manager for rate limiting
class ConnectionManager:
    """
    Manages connections to prevent FloodWait errors by implementing rate limiting
    and connection pooling.
    """
    _locks: Dict[str, asyncio.Lock] = {}
    _last_request_time: Dict[str, float] = {}
    _request_counts: Dict[str, int] = {}
    _global_lock = asyncio.Lock()
    
    # Rate limiting configuration
    REQUEST_INTERVAL = 0.5  # Minimum time between requests in seconds
    MAX_REQUESTS_PER_MINUTE = 20  # Maximum allowed requests per minute
    COOL_DOWN_PERIOD = 60  # Cool down period in seconds when rate limit is reached
    
    @classmethod
    async def with_connection_lock(cls, connection_id: str, coro: Any):
        """
        Execute a coroutine with a connection lock to prevent concurrent API calls
        to the same resource and implement rate limiting.
        
        Args:
            connection_id: Unique identifier for the connection
            coro: Coroutine to execute
            
        Returns:
            The result of the coroutine
        """
        # Handle the case where connection_id might be None
        if not connection_id:
            logger.warning("Invalid connection ID provided. Using default connection.")
            connection_id = "default_connection"
            
        # Ensure we have a lock for this connection
        async with cls._global_lock:
            if connection_id not in cls._locks:
                cls._locks[connection_id] = asyncio.Lock()
                cls._last_request_time[connection_id] = 0
                cls._request_counts[connection_id] = 0
        
        # Acquire the lock for this connection
        async with cls._locks[connection_id]:
            # Check if we need to apply rate limiting
            current_time = time.time()
            time_since_last_request = current_time - cls._last_request_time.get(connection_id, 0)
            
            # Reset request count if a minute has passed
            if time_since_last_request > 60:
                cls._request_counts[connection_id] = 0
            
            # Apply cool down if we've exceeded the rate limit
            if cls._request_counts[connection_id] >= cls.MAX_REQUESTS_PER_MINUTE:
                logger.warning(f"Rate limit reached for {connection_id}, cooling down for {cls.COOL_DOWN_PERIOD} seconds")
                await asyncio.sleep(cls.COOL_DOWN_PERIOD)
                cls._request_counts[connection_id] = 0
            
            # Ensure minimum interval between requests
            if time_since_last_request < cls.REQUEST_INTERVAL:
                await asyncio.sleep(cls.REQUEST_INTERVAL - time_since_last_request)
            
            # Update tracking data
            cls._last_request_time[connection_id] = time.time()
            cls._request_counts[connection_id] += 1
            
            # Execute the coroutine with error handling
            try:
                # If coro is awaitable directly, await it
                if hasattr(coro, "__await__"):
                    return await coro
                # If not, it might be a function that returns a coroutine
                elif callable(coro):
                    return await coro()
                else:
                    logger.error(f"Invalid coroutine provided: {type(coro)}")
                    raise ValueError(f"Invalid coroutine provided: {type(coro)}")
            except FloodWait as e:
                wait_time = e.value if hasattr(e, 'value') else e.x
                logger.warning(f"FloodWait in ConnectionManager: waiting for {wait_time} seconds")
                await asyncio.sleep(wait_time + 5)  # Add 5 seconds buffer
                # Try again after waiting
                return await cls.with_connection_lock(connection_id, coro)
            except Exception as e:
                logger.error(f"Error in ConnectionManager: {str(e)}")
                raise


async def exponential_backoff(attempt: int, base_delay: float = 1.0, max_delay: float = 60.0) -> float:
    """
    Calculate delay with exponential backoff and jitter for retries.
    
    Args:
        attempt: The current attempt number (starting from 1)
        base_delay: The base delay in seconds
        max_delay: Maximum delay in seconds
        
    Returns:
        The calculated delay in seconds
    """
    # Calculate exponential backoff
    delay = min(base_delay * (2 ** (attempt - 1)), max_delay)
    # Add jitter (±25%)
    jitter = delay * 0.25
    delay = delay + random.uniform(-jitter, jitter)
    return delay


def retry_with_backoff(max_retries: int = 5, initial_delay: float = 1.0, max_delay: float = 60.0):
    """
    Decorator to retry functions with exponential backoff when FloodWait or connection errors occur.
    
    Args:
        max_retries: Maximum number of retry attempts
        initial_delay: Initial delay between retries in seconds
        max_delay: Maximum delay between retries in seconds
    """
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            retries = 0
            while True:
                try:
                    return await func(*args, **kwargs)
                except FloodWait as e:
                    # Handle Telegram's FloodWait explicitly
                    wait_time = e.value if hasattr(e, 'value') else e.x
                    logger.warning(f"FloodWait error: waiting for {wait_time} seconds")
                    await asyncio.sleep(wait_time + 5)  # Add 5 seconds buffer
                    # Don't count FloodWait against retry limit as it's a server instruction
                    continue
                except (ConnectionError, TimeoutError, asyncio.TimeoutError) as e:
                    retries += 1
                    if retries > max_retries:
                        logger.error(f"Maximum retries ({max_retries}) exceeded: {str(e)}")
                        raise
                    
                    delay = await exponential_backoff(retries, initial_delay, max_delay)
                    logger.info(f"Connection error: {str(e)}. Retrying in {delay:.2f} seconds (attempt {retries}/{max_retries})")
                    await asyncio.sleep(delay)
                except (BadRequest, Unauthorized, Forbidden) as e:
                    # Don't retry client errors
                    logger.error(f"Client error: {str(e)}")
                    raise
                except RPCError as e:
                    retries += 1
                    if retries > max_retries:
                        logger.error(f"Maximum retries ({max_retries}) exceeded: {str(e)}")
                        raise
                    
                    delay = await exponential_backoff(retries, initial_delay, max_delay)
                    logger.info(f"RPC error: {str(e)}. Retrying in {delay:.2f} seconds (attempt {retries}/{max_retries})")
                    await asyncio.sleep(delay)
                except Exception as e:
                    # Log unexpected errors but don't retry
                    logger.error(f"Unexpected error: {str(e)}")
                    raise
        return wrapper
    return decorator


async def safe_execute(func: Callable, *args, **kwargs) -> Optional[Any]:
    """
    Safely execute a function with error handling.
    
    Args:
        func: The function to execute
        *args: Arguments to pass to the function
        **kwargs: Keyword arguments to pass to the function
        
    Returns:
        The result of the function or None if an error occurred
    """
    try:
        if func is None:
            logger.error("Attempted to execute None function")
            return None
            
        return await func(*args, **kwargs)
    except FloodWait as e:
        wait_time = e.value if hasattr(e, 'value') else e.x
        logger.warning(f"FloodWait error in {func.__name__}: waiting for {wait_time} seconds")
        await asyncio.sleep(wait_time + 5)  # Add 5 seconds buffer
        return await safe_execute(func, *args, **kwargs)
    except Exception as e:
        logger.error(f"Error in {func.__name__ if func else 'unknown'}: {str(e)}")
        return None


async def run_with_lock(lock: asyncio.Lock, func: Callable, *args, **kwargs) -> Any:
    """
    Run a function with a lock to prevent concurrent execution.
    
    Args:
        lock: The lock to acquire
        func: The function to execute
        *args: Arguments to pass to the function
        **kwargs: Keyword arguments to pass to the function
        
    Returns:
        The result of the function
    """
    async with lock:
        return await func(*args, **kwargs)


async def run_with_timeout(func: Callable, timeout: float, *args, **kwargs) -> Any:
    """
    Run a function with a timeout.
    
    Args:
        func: The function to execute
        timeout: Timeout in seconds
        *args: Arguments to pass to the function
        **kwargs: Keyword arguments to pass to the function
        
    Returns:
        The result of the function
        
    Raises:
        asyncio.TimeoutError: If the function takes longer than the timeout
    """
    return await asyncio.wait_for(func(*args, **kwargs), timeout=timeout)