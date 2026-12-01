"""LangGraph orchestrator for the lecture upload workflow."""

import io
import logging
import re
from pathlib import Path
from typing import TypedDict

from langgraph.graph import StateGraph, END

from src.config.settings import settings
from src.models.lecture import Lecture
from src.services.google_drive import GoogleDriveService
from src.services.s3_upload import S3UploadService
from src.services.ffmpeg_converter import FFmpegConverter
from src.services.loop_clip import LoopClipMaker
from src.services.captivate import CaptivateService
from src.services.wordpress import WordPressService
from src.services.tracking import ProcessingTracker
from src.utils.hebrew_dates import format_lecture_title, get_category_for_date, get_hebrew_date_string


logger = logging.getLogger(__name__)


class WorkflowState(TypedDict):
    """State object passed between workflow nodes."""

    lecture: Lecture
    video_path: Path | None
    mp3_path: Path | None
    s3_url: str | None
    s3_key: str | None
    s3_embed_code: str | None
    loop_url: str | None
    loop_poster_url: str | None
    loop_start: int | None
    captivate_episode_id: str | None
    captivate_mp3_url: str | None
    captivate_embed_code: str | None
    audio_url: str | None
    wordpress_post_id: int | None
    wordpress_post_url: str | None
    errors: list[str]
    current_step: str


def sanitize_filename(filename: str) -> str:
    """Sanitize filename for S3 key (remove special characters)."""
    # Remove RTL/LTR markers and other unicode control characters
    filename = re.sub(r'[\u200e\u200f\u202a-\u202e]', '', filename)
    # Replace spaces and special chars with underscores
    filename = re.sub(r'[^\w\-.]', '_', filename)
    # Remove multiple underscores
    filename = re.sub(r'_+', '_', filename)
    return filename.strip('_')


class LectureWorkflow:
    """Orchestrates the lecture upload workflow using LangGraph.

    Optimized flow (no local video download):
    1. Stream video from Google Drive directly to S3
    2. Cut a short background loop for the post's card
    3. FFmpeg reads from S3 URL to create MP3 (only MP3 saved locally)
    3. Upload MP3 to S3 (audio/lectures/), or Captivate.fm if AUDIO_DESTINATION=captivate
    4. Create WordPress draft post
    5. Cleanup (only MP3 to delete)
    """

    def __init__(self):
        """Initialize the workflow with all services."""
        self.drive_service = GoogleDriveService()
        self.s3_service = S3UploadService()
        self.ffmpeg_converter = FFmpegConverter()
        self.loop_maker = LoopClipMaker()
        self.captivate_service = CaptivateService()
        self.wordpress_service = WordPressService()
        self.tracker = ProcessingTracker()
        self.graph = self._build_graph()

    def _build_graph(self) -> StateGraph:
        """Build the LangGraph workflow."""
        workflow = StateGraph(WorkflowState)

        # Add nodes - optimized flow
        workflow.add_node("stream_to_s3", self._stream_to_s3)
        workflow.add_node("generate_loop", self._generate_loop)
        workflow.add_node("convert_to_mp3", self._convert_to_mp3)
        workflow.add_node("upload_audio", self._upload_audio)
        workflow.add_node("create_wordpress_post", self._create_wordpress_post)
        workflow.add_node("cleanup", self._cleanup)

        # Define edges (linear flow)
        workflow.set_entry_point("stream_to_s3")
        workflow.add_edge("stream_to_s3", "generate_loop")
        workflow.add_edge("generate_loop", "convert_to_mp3")
        workflow.add_edge("convert_to_mp3", "upload_audio")
        workflow.add_edge("upload_audio", "create_wordpress_post")
        workflow.add_edge("create_wordpress_post", "cleanup")
        workflow.add_edge("cleanup", END)

        return workflow.compile()

    def _stream_to_s3(self, state: WorkflowState) -> WorkflowState:
        """Stream video directly from Google Drive to S3 (no local download)."""
        logger.info(f"Streaming video to S3: {state['lecture'].filename}")
        state["current_step"] = "stream_to_s3"

        try:
            # Create sanitized S3 key
            s3_key = f"videos/{sanitize_filename(state['lecture'].filename)}"
            if not s3_key.endswith('.mp4'):
                s3_key += '.mp4'

            # Stream from Google Drive to S3
            from googleapiclient.http import MediaIoBaseDownload

            request = self.drive_service.service.files().get_media(
                fileId=state["lecture"].drive_file_id
            )
            buffer = io.BytesIO()
            downloader = MediaIoBaseDownload(buffer, request)

            logger.info("Downloading from Google Drive...")
            done = False
            while not done:
                status, done = downloader.next_chunk()
                if status:
                    logger.info(f"Download progress: {int(status.progress() * 100)}%")

            buffer.seek(0)

            logger.info("Uploading to S3...")
            s3_url = self.s3_service.upload_fileobj(
                buffer, s3_key, content_type="video/mp4"
            )

            state["s3_url"] = s3_url
            state["s3_key"] = s3_key
            state["s3_embed_code"] = self.s3_service.generate_video_embed(s3_url)
            state["lecture"].s3_url = s3_url
            state["lecture"].s3_embed_code = state["s3_embed_code"]

            logger.info(f"Streamed to S3: {s3_url}")
        except Exception as e:
            error = f"Failed to stream to S3: {e}"
            logger.error(error)
            state["errors"].append(error)
            state["lecture"].add_error(error)

        return state

    def _generate_loop(self, state: WorkflowState) -> WorkflowState:
        """Cut the six seconds that will sit behind this lecture's card.

        Decorative, so a failure here is logged and stepped over rather than
        added to the lecture's errors — a card without a loop is the card the
        site had yesterday, and the audio still matters more.
        """
        state["current_step"] = "generate_loop"

        if not settings.LOOP_ENABLED:
            return state

        if not state["s3_url"]:
            logger.warning("No S3 URL to cut a loop from")
            return state

        try:
            settings.ensure_temp_dir()
            basename = sanitize_filename(state["lecture"].filename)
            if basename.endswith(".mp4"):
                basename = basename[:-4]

            result = self.loop_maker.make(
                video_url=state["s3_url"],
                output_dir=settings.TEMP_DOWNLOAD_PATH,
                basename=f"{basename}-loop",
                start=settings.LOOP_START,
            )

            # The offset is in the key, so asking for a different frame later
            # writes a new object rather than hiding behind a cached one.
            key = f"{settings.LOOP_S3_PREFIX}/{basename}-{result['start']}"
            state["loop_url"] = self.s3_service.upload_file(
                result["clip"], f"{key}.mp4", content_type="video/mp4"
            )
            state["loop_poster_url"] = self.s3_service.upload_file(
                result["poster"], f"{key}.jpg", content_type="image/jpeg"
            )
            state["loop_start"] = result["start"]

            for path in (result["clip"], result["poster"]):
                path.unlink(missing_ok=True)

            logger.info(f"Card loop ready: {state['loop_url']}")
        except Exception as e:
            logger.warning(f"Could not make a card loop: {e}")

        return state

    def _convert_to_mp3(self, state: WorkflowState) -> WorkflowState:
        """Convert video to MP3 by reading directly from S3 URL."""
        logger.info("Converting video to MP3 from S3 URL")
        state["current_step"] = "convert_to_mp3"

        if not state["s3_url"]:
            state["errors"].append("No S3 URL to convert from")
            return state

        try:
            # Create output path for MP3
            settings.ensure_temp_dir()
            mp3_filename = sanitize_filename(state["lecture"].filename)
            if mp3_filename.endswith('.mp4'):
                mp3_filename = mp3_filename[:-4]
            mp3_path = settings.TEMP_DOWNLOAD_PATH / f"{mp3_filename}.mp3"

            # FFmpeg reads directly from S3 URL
            # Use 128k bitrate to keep file size under Captivate's 400MB limit
            logger.info(f"FFmpeg converting from URL: {state['s3_url']}")
            mp3_path = self.ffmpeg_converter.convert_url_to_mp3(
                video_url=state["s3_url"],
                output_path=mp3_path,
                bitrate="128k",
            )

            state["mp3_path"] = mp3_path
            state["lecture"].mp3_path = mp3_path
            logger.info(f"Converted to MP3: {mp3_path}")
        except Exception as e:
            error = f"Failed to convert to MP3: {e}"
            logger.error(error)
            state["errors"].append(error)
            state["lecture"].add_error(error)

        return state

    def _upload_audio(self, state: WorkflowState) -> WorkflowState:
        """Put the MP3 where the site plays it from: our own bucket by default."""
        if settings.AUDIO_DESTINATION == "captivate":
            return self._upload_to_captivate(state)
        state = self._upload_mp3_to_s3(state)
        if not state.get("audio_url") and state["mp3_path"]:
            # Never publish a lecture without audio: fall back to Captivate.
            logger.warning("S3 audio upload failed; falling back to Captivate")
            state = self._upload_to_captivate(state)
            if state.get("captivate_mp3_url"):
                # Recovered: report it as a warning so the run still counts as a success.
                state["errors"] = [
                    "Used Captivate because the S3 audio upload failed: " + e
                    if e.startswith("Failed to upload MP3 to S3") else e
                    for e in state["errors"]
                ]
        return state

    def _upload_mp3_to_s3(self, state: WorkflowState) -> WorkflowState:
        """Upload MP3 to S3; the site serves it through the CDN with its own player."""
        logger.info("Uploading MP3 to S3")
        state["current_step"] = "upload_audio"

        if not state["mp3_path"]:
            state["errors"].append("No MP3 file to upload")
            return state

        try:
            s3_key = f"audio/lectures/{state['mp3_path'].name}"
            state["audio_url"] = self.s3_service.upload_file(
                file_path=state["mp3_path"],
                s3_key=s3_key,
                content_type="audio/mpeg",
            )
            logger.info(f"Uploaded MP3 to S3: {state['audio_url']}")
        except Exception as e:
            error = f"Failed to upload MP3 to S3: {e}"
            logger.error(error)
            state["errors"].append(error)
            state["lecture"].add_error(error)

        return state

    def _upload_to_captivate(self, state: WorkflowState) -> WorkflowState:
        """Upload MP3 to Captivate.fm."""
        logger.info("Uploading to Captivate.fm")
        state["current_step"] = "upload_to_captivate"

        if not state["mp3_path"]:
            state["errors"].append("No MP3 file to upload")
            return state

        try:
            # Use the same Hebrew-formatted title as WordPress
            formatted_title = format_lecture_title(
                state["lecture"].filename,
                state["lecture"].lecture_date
            )
            
            result = self.captivate_service.upload_episode(
                mp3_path=state["mp3_path"],
                title=formatted_title,
                description=f"הרצאה מתאריך {state['lecture'].formatted_date}",
                publish=True,
            )
            state["captivate_episode_id"] = result["episode_id"]
            state["captivate_mp3_url"] = result["mp3_url"]
            state["captivate_embed_code"] = result["embed_code"]

            state["lecture"].captivate_episode_id = result["episode_id"]
            state["lecture"].captivate_mp3_url = result["mp3_url"]
            state["lecture"].captivate_embed_code = result["embed_code"]

            logger.info(f"Uploaded to Captivate: {result['episode_id']}")
        except Exception as e:
            error = f"Failed to upload to Captivate: {e}"
            logger.error(error)
            state["errors"].append(error)
            state["lecture"].add_error(error)

        return state

    def _create_wordpress_post(self, state: WorkflowState) -> WorkflowState:
        """Create WordPress draft post with Hebrew formatted title and category."""
        logger.info("Creating WordPress draft post")
        state["current_step"] = "create_wordpress_post"

        try:
            lecture = state["lecture"]
            
            # Format the title with Hebrew day and date
            formatted_title = format_lecture_title(
                lecture.filename,
                lecture.lecture_date
            )
            
            # Find the Hebrew year category (e.g., תשפ"ו)
            category_ids = None
            if lecture.lecture_date:
                year_category = get_category_for_date(lecture.lecture_date)
                cat_id = self.wordpress_service.find_category_by_name(year_category)
                if cat_id:
                    category_ids = [cat_id]
                    logger.info(f"Using category: {year_category} (ID: {cat_id})")
                else:
                    logger.info(f"Category not found: {year_category}")
            
            # Build ACF custom fields
            acf_meta = {}
            
            # Lecture details fields
            if lecture.lecture_date:
                # Hebrew date (e.g., "כ"ח טבת")
                acf_meta["hebrew_date"] = get_hebrew_date_string(lecture.lecture_date)
                # Gregorian date (e.g., "14.1.26")
                acf_meta["gregorian_date"] = lecture.lecture_date.strftime("%d.%m.%y")
            
            # Captivate fields
            if state.get("captivate_episode_id"):
                episode_id = state["captivate_episode_id"]
                acf_meta["captivate_episode_player_url"] = f"https://player.captivate.fm/episode/{episode_id}"
            
            if state.get("captivate_mp3_url"):
                acf_meta["captivate_episode_mp3_url"] = state["captivate_mp3_url"]
                acf_meta["audio_file"] = state["captivate_mp3_url"]
            if state.get("audio_url"):
                acf_meta["audio_file"] = state["audio_url"]

            # Card background loop
            if state.get("loop_url"):
                acf_meta["loop_video"] = state["loop_url"]
                acf_meta["loop_poster"] = state["loop_poster_url"] or ""
                acf_meta["loop_start"] = str(state["loop_start"])
            
            # Simple content - just the video since theme handles audio player
            content = ""
            if lecture.s3_url:
                poster_attr = f' poster="{settings.VIDEO_POSTER_URL}"' if settings.VIDEO_POSTER_URL else ''
                content = (
                    f"<h2>צפייה בהרצאה</h2>\n"
                    f'<video controls width="100%" preload="metadata"{poster_attr}>\n'
                    f'  <source src="{lecture.s3_url}" type="video/mp4">\n'
                    f"  הדפדפן שלך לא תומך בתגית וידאו.\n"
                    f"</video>"
                )
            
            # Create the post with meta fields (registered via functions.php)
            result = self.wordpress_service.create_draft_post(
                title=formatted_title,
                content=content,
                categories=category_ids,
                status="publish",
                meta=acf_meta,
            )
            
            state["wordpress_post_id"] = result["post_id"]
            state["wordpress_post_url"] = result["post_url"]

            state["lecture"].wordpress_post_id = result["post_id"]
            state["lecture"].wordpress_post_url = result["post_url"]

            logger.info(f"Created WordPress post: {result['post_id']} - {formatted_title}")
            logger.info(f"Meta fields: {list(acf_meta.keys())}")
        except Exception as e:
            error = f"Failed to create WordPress post: {e}"
            logger.error(error)
            state["errors"].append(error)
            state["lecture"].add_error(error)

        return state

    def _cleanup(self, state: WorkflowState) -> WorkflowState:
        """Clean up temporary files (only MP3 now, no local video)."""
        logger.info("Cleaning up temporary files")
        state["current_step"] = "cleanup"

        try:
            # Only MP3 needs cleanup (video was streamed directly to S3)
            if state["mp3_path"] and state["mp3_path"].exists():
                state["mp3_path"].unlink()
                logger.info(f"Deleted: {state['mp3_path']}")

            state["lecture"].processed = True
        except Exception as e:
            error = f"Cleanup warning: {e}"
            logger.warning(error)
            # Don't add to errors - cleanup failures are non-critical

        return state

    def process_lecture(self, lecture: Lecture) -> WorkflowState:
        """Process a single lecture through the workflow.

        Args:
            lecture: The Lecture object to process.

        Returns:
            The final workflow state.
        """
        # Check if already processed
        if self.tracker.is_processed(lecture.drive_file_id):
            logger.info(f"Skipping already processed: {lecture.filename}")
            return {
                "lecture": lecture,
                "video_path": None,
                "mp3_path": None,
                "s3_url": None,
                "s3_key": None,
                "s3_embed_code": None,
                "loop_url": None,
                "loop_poster_url": None,
                "loop_start": None,
                "captivate_episode_id": None,
                "captivate_mp3_url": None,
                "captivate_embed_code": None,
                "audio_url": None,
                "wordpress_post_id": None,
                "wordpress_post_url": None,
                "errors": [],
                "current_step": "skipped",
            }

        initial_state: WorkflowState = {
            "lecture": lecture,
            "video_path": None,
            "mp3_path": None,
            "s3_url": None,
            "s3_key": None,
            "s3_embed_code": None,
            "loop_url": None,
            "loop_poster_url": None,
            "loop_start": None,
            "captivate_episode_id": None,
            "captivate_mp3_url": None,
            "captivate_embed_code": None,
            "audio_url": None,
            "wordpress_post_id": None,
            "wordpress_post_url": None,
            "errors": [],
            "current_step": "init",
        }

        result = self.graph.invoke(initial_state)

        # Mark as processed if WordPress post was created (core success)
        # Captivate failures are treated as warnings, not critical errors
        if result["wordpress_post_url"]:
            self.tracker.mark_processed(
                file_id=lecture.drive_file_id,
                filename=lecture.filename,
                wordpress_url=result["wordpress_post_url"],
                captivate_episode_id=result.get("captivate_episode_id"),
                s3_url=result.get("s3_url"),
            )
            # Separate Captivate errors from critical errors for reporting
            result["captivate_warnings"] = [e for e in result["errors"] if "Captivate" in e]
            result["critical_errors"] = [e for e in result["errors"] if "Captivate" not in e]
        else:
            result["captivate_warnings"] = []
            result["critical_errors"] = result["errors"]

        return result

    def process_new_lectures(self) -> list[WorkflowState]:
        """Find and process all new lectures.

        Returns:
            List of final workflow states for each lecture.
        """
        # Get all files and filter out already processed
        all_files = self.drive_service.list_video_files()
        unprocessed = self.tracker.get_unprocessed_files(all_files)
        
        logger.info(f"Found {len(all_files)} total files, {len(unprocessed)} unprocessed")

        # Minimum duration: 10 minutes (in milliseconds)
        MIN_DURATION_MS = 10 * 60 * 1000

        results = []
        for file_info in unprocessed:
            # Check video duration - skip if less than 10 minutes
            video_metadata = file_info.get("videoMediaMetadata", {})
            duration_ms = video_metadata.get("durationMillis")
            
            if duration_ms:
                duration_ms = int(duration_ms)
                duration_min = duration_ms / 1000 / 60
                if duration_ms < MIN_DURATION_MS:
                    logger.info(f"Skipping {file_info['name']} - too short ({duration_min:.1f} minutes)")
                    # Mark as processed so we don't check it again
                    self.tracker.mark_processed(file_info["id"], file_info["name"], skipped=True)
                    continue
                logger.info(f"Video duration: {duration_min:.1f} minutes")
            
            lecture = Lecture.from_drive_file(file_info["id"], file_info["name"])
            logger.info(f"Processing: {lecture.title}")
            result = self.process_lecture(lecture)
            results.append(result)

            if result["errors"]:
                logger.warning(f"Completed with errors: {result['errors']}")
            else:
                logger.info("Completed successfully")

        return results
