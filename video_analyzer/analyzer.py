from typing import List, Dict, Any, Optional
import logging
import re
from .clients.llm_client import LLMClient
from .prompt import PromptLoader
from .frame import Frame
from .audio_processor import AudioTranscript

logger = logging.getLogger(__name__)

def find_verdict(answer: Optional[str]) -> Optional[str]:
    """Return "yes" or "no" if the answer starts with that word, as asked for in the brief prompts."""
    match = re.match(r"\W*(yes|no)\b", answer or "", re.IGNORECASE)
    return match.group(1).lower() if match else None

def find_reference_frame(frames: List[Frame], frame_analyses: List[Dict[str, Any]],
                         video_description: Optional[Dict[str, Any]]) -> Optional[Frame]:
    """Return the first frame that shows why a yes/no question was answered with yes."""
    if find_verdict((video_description or {}).get("response")) != "yes":
        return None
    for frame, analysis in zip(frames, frame_analyses):
        if find_verdict(analysis.get("response")) == "yes":
            return frame
    return None

class VideoAnalyzer:
    def __init__(self, client: LLMClient, model: str, prompt_loader: PromptLoader, temperature: float, user_prompt: str = "", brief: bool = False):
        """Initialize the VideoAnalyzer.
        
        Args:
            client: LLM client for making API calls
            model: Name of the model to use
            prompt_loader: Loader for prompt templates
            user_prompt: Optional user question about the video that will be injected into frame analysis
                        and video description prompts using the {prompt} token
            brief: Only answer the user question in a few words instead of describing the video
        """
        self.client = client
        self.model = model
        self.prompt_loader = prompt_loader
        self.temperature = temperature
        self.user_prompt = user_prompt  # Store user's question about the video
        self.brief = brief
        self._load_prompts()
        self.previous_analyses = []
        
    def _format_user_prompt(self) -> str:
        """Format the user's prompt by adding prefix if not empty."""
        if self.user_prompt:
            return f"I want to know {self.user_prompt}"
        return ""
        
    def _load_prompts(self):
        """Load prompts from files."""
        if self.brief:
            self.frame_prompt = self.prompt_loader.get_by_path("frame_analysis/brief_frame.txt")
            self.video_prompt = self.prompt_loader.get_by_path("frame_analysis/brief_answer.txt")
            return
        self.frame_prompt = self.prompt_loader.get_by_index(0)  # Frame Analysis prompt
        self.video_prompt = self.prompt_loader.get_by_index(1)  # Video Reconstruction prompt

    def _build_frame_prompt(self, frame: Frame) -> str:
        """Fill in the prompt template for a single frame."""
        if self.brief:
            # Without the previous analyses, which would take longer to read with every frame
            prompt = self.frame_prompt.replace("{TIMESTAMP}", f"{frame.timestamp:.2f}")
            return prompt.replace("{prompt}", self.user_prompt)
        
        # Replace {PREVIOUS_FRAMES} token with formatted previous analyses
        # Replace tokens in the prompt template
        prompt = self.frame_prompt.replace("{PREVIOUS_FRAMES}", self._format_previous_analyses())
        prompt = prompt.replace("{prompt}", self._format_user_prompt())
        return f"{prompt}\nThis is frame {frame.number} captured at {frame.timestamp:.2f} seconds."

    def _format_previous_analyses(self) -> str:
        """Format previous frame analyses for inclusion in prompt."""
        if not self.previous_analyses:
            return ""
            
        formatted_analyses = []
        for i, analysis in enumerate(self.previous_analyses):
            formatted_analysis = (
                f"Frame {i}\n"
                f"{analysis.get('response', 'No analysis available')}\n"
            )
            formatted_analyses.append(formatted_analysis)
            
        return "\n".join(formatted_analyses)

    def analyze_frame(self, frame: Frame) -> Dict[str, Any]:
        """Analyze a single frame using the LLM."""
        prompt = self._build_frame_prompt(frame)
        
        try:
            response = self.client.generate(
                prompt=prompt,
                image_path=str(frame.path),
                model=self.model,
                temperature=self.temperature,
                num_predict=100 if self.brief else 300
            )
            logger.debug(f"Successfully analyzed frame {frame.number}")
            
            # Store the analysis for future frames
            analysis_result = {k: v for k, v in response.items() if k != "context"}
            analysis_result["timestamp"] = frame.timestamp
            self.previous_analyses.append(analysis_result)
            
            return analysis_result
        except Exception as e:
            logger.error(f"Error analyzing frame {frame.number}: {e}")
            error_result = {"response": f"Error analyzing frame {frame.number}: {str(e)}", "timestamp": frame.timestamp}
            self.previous_analyses.append(error_result)
            return error_result

    def reconstruct_video(self, frame_analyses: List[Dict[str, Any]], frames: List[Frame], 
                         transcript: Optional[AudioTranscript] = None) -> Dict[str, Any]:
        """Reconstruct video description from frame analyses and transcript."""
        frame_notes = []
        for i, (frame, analysis) in enumerate(zip(frames, frame_analyses)):
            heading = f"At {frame.timestamp:.2f} seconds:" if self.brief else f"Frame {i} ({frame.timestamp:.2f}s):"
            frame_note = f"{heading}\n{analysis.get('response', 'No analysis available')}"
            frame_notes.append(frame_note)
        
        analysis_text = "\n\n".join(frame_notes)
        
        # Get first frame analysis
        first_frame_text = ""
        if frame_analyses and len(frame_analyses) > 0:
            first_frame_text = frame_analyses[0].get('response', '')
        
        # Include transcript information if available
        transcript_text = ""
        if transcript and transcript.text.strip():
            transcript_text = transcript.text
        
        # Replace tokens in the prompt template
        prompt = self.video_prompt.replace("{prompt}", self.user_prompt if self.brief else self._format_user_prompt())
        prompt = prompt.replace("{FRAME_NOTES}", analysis_text)
        prompt = prompt.replace("{FIRST_FRAME}", first_frame_text)
        prompt = prompt.replace("{TRANSCRIPT}", transcript_text or ("not available" if self.brief else ""))
        
        try:
            response = self.client.generate(
                prompt=prompt,
                model=self.model,
                temperature=self.temperature,
                num_predict=200 if self.brief else 1000
            )
            logger.info("Successfully reconstructed video description")
            return {k: v for k, v in response.items() if k != "context"}
        except Exception as e:
            logger.error(f"Error reconstructing video: {e}")
            return {"response": f"Error reconstructing video: {str(e)}"}
