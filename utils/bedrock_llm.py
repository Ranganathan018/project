import boto3
import json
import re

def run_bedrock_llm(prompt, model_id, region, temperature, max_tokens, inference_profile_arn=None):
    client = boto3.client("bedrock-runtime", region_name=region)

    # Meta Llama models use a different format than Anthropic models
    body = {
        "prompt": prompt,
        "max_gen_len": max_tokens,
        "temperature": temperature
    }

    # Use inference profile ARN as modelId if provided, otherwise use the base model_id
    model_id_to_use = inference_profile_arn if inference_profile_arn else model_id
    
    invoke_args = {
        "modelId": model_id_to_use,
        "body": json.dumps(body)
    }

    response = client.invoke_model(**invoke_args)

    output = json.loads(response["body"].read())

    # Meta Llama models return the response in "generation" field
    generation_text = output["generation"]
    
    # Extract only the JSON portion from the response, removing any explanatory text
    def extract_json_from_text(text):
        """Extract JSON object from text that may contain explanatory text before/after."""
        if not isinstance(text, str):
            return text
        
        # Try to find JSON object boundaries
        # Look for the first { and match it with the corresponding }
        text = text.strip()
        
        # Try direct JSON parsing first
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
        
        # Find the first occurrence of { and try to extract JSON from there
        first_brace = text.find('{')
        if first_brace == -1:
            return text
        
        # Try to find the matching closing brace
        brace_count = 0
        for i in range(first_brace, len(text)):
            if text[i] == '{':
                brace_count += 1
            elif text[i] == '}':
                brace_count -= 1
                if brace_count == 0:
                    # Found matching closing brace
                    json_str = text[first_brace:i+1]
                    try:
                        return json.loads(json_str)
                    except json.JSONDecodeError:
                        break
        
        # If that didn't work, try regex to find JSON object
        json_pattern = r'\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}'
        matches = re.findall(json_pattern, text, re.DOTALL)
        if matches:
            # Try the longest match (most likely to be complete JSON)
            for match in sorted(matches, key=len, reverse=True):
                try:
                    return json.loads(match)
                except json.JSONDecodeError:
                    continue
        
        # Last resort: return the text as-is
        return text
    
    # Extract and parse JSON
    parsed_json = extract_json_from_text(generation_text)
    
    # If it's still a string, try one more time to parse it
    if isinstance(parsed_json, str):
        try:
            parsed_json = json.loads(parsed_json)
        except (json.JSONDecodeError, TypeError):
            pass
    
    return parsed_json
