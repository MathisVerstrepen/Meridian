# Meridian 1.7.21-beta

Meridian `1.7.21-beta` fixes image generation with OpenRouter's image-only models, such as GPT Image 2.5 and 2.6, and adds an automatic aspect ratio to the image playground.

## Highlights

### GPT Image and Other Image-Only Models

- Send models that only output images to OpenRouter's Images API. GPT Image 2.5 and 2.6 previously failed with a 404 because every request went to `chat/completions`. The fix covers the image playground, the image editor, and the chat image tool.
- Keep models that also output text, such as Gemini image models, on their existing endpoint.
- Only send the aspect ratio and resolution that a model advertises, and use its closest supported ratio when needed. Models without a resolution setting, such as GPT Image, ignore the selected resolution.
- Report too many reference images or SVG-only models before the paid request, and allow up to 10 minutes for a render on this endpoint.

### Automatic Aspect Ratio

- Add an **Auto** aspect ratio to the image playground, now selected by default, that lets the model choose the output shape.
- Show the measured ratio of Auto images in the gallery, using the closest common ratio.
- Hide Auto for Alibaba models, which only support `1:1`.

## Self-Hosting and Upgrade Notes

Meridian `1.7.21-beta` introduces no database migrations, new configuration keys, new secrets, or dependency changes.

- Update matching frontend and API images: the previous API rejects the Auto aspect ratio.
- Review release PR CI and merge manually. Release automation does not deploy or restart production services.
