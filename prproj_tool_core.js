const fs = require("fs");
const path = require("path");
const zlib = require("zlib");

const TICK_BASE = 254016000000;
const DEFAULT_XML_OPTIONS = {
  skipNested: true,
  skipAdjustmentLayers: true,
  preserveTrackLayout: true,
};
const ADJUSTMENT_LAYER_RE = /(adjustment\s*layer|adjustment|调整图层|调整层)/i;

function fail(message, details) {
  const payload = { ok: false, error: message };
  if (details) {
    payload.details = details;
  }
  process.stdout.write(`${JSON.stringify(payload, null, 2)}\n`);
  process.exit(1);
}

function ok(data) {
  process.stdout.write(`${JSON.stringify({ ok: true, ...data }, null, 2)}\n`);
}

function extractTag(text, tag) {
  const match = text.match(new RegExp(`<${tag}>([\\s\\S]*?)</${tag}>`));
  return match ? match[1].trim() : null;
}

function extractObjectRef(text, tag) {
  const match = text.match(new RegExp(`<${tag}[^>]*ObjectRef="([^"]+)"[^>]*/>`));
  return match ? match[1] : null;
}

function extractObjectURef(text, tag) {
  const match = text.match(new RegExp(`<${tag}[^>]*ObjectURef="([^"]+)"[^>]*/>`));
  return match ? match[1] : null;
}

function extractAllObjectRefs(text, tag) {
  const refs = [];
  const regex = new RegExp(`<${tag}[^>]*ObjectRef="([^"]+)"[^>]*/>`, "g");
  let match;
  while ((match = regex.exec(text))) {
    refs.push(match[1]);
  }
  return refs;
}

function extractAllObjectURefs(text, tag) {
  const refs = [];
  const regex = new RegExp(`<${tag}[^>]*ObjectURef="([^"]+)"[^>]*/>`, "g");
  let match;
  while ((match = regex.exec(text))) {
    refs.push(match[1]);
  }
  return refs;
}

function countAudioChannels(layoutText) {
  if (!layoutText) {
    return 0;
  }
  const matches = layoutText.match(/\{[^}]*\}/g);
  return matches ? matches.length : 0;
}

function getFrameRateFromTicks(ticks) {
  if (!ticks) {
    return null;
  }
  return Math.round(TICK_BASE / Number(ticks));
}

function roundFrames(value, ticksPerFrame) {
  return Math.round(Number(value || 0) / Number(ticksPerFrame || 1));
}

function floorFrames(value, ticksPerFrame) {
  return Math.floor(Number(value || 0) / Number(ticksPerFrame || 1));
}

function xmlEscape(value) {
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

function pathToPathUrl(filePath) {
  return `file://localhost${encodeURI(filePath)}`;
}

function pathToLowercasePathUrl(filePath) {
  return `file://localhost${encodeURI(filePath).replace(/%[0-9A-F]{2}/g, (match) => match.toLowerCase())}`;
}

function normalizePathForLookup(filePath) {
  return String(filePath || "").replace(/\\/g, "/");
}

function getInnerXml(block) {
  return String(block || "").replace(/^<[^>]+>/, "").replace(/<\/[^>]+>\s*$/, "");
}

function findMatchingTagBlock(text, tag, startIndex = 0) {
  const openRegex = new RegExp(`<${tag}\\b[^>]*>`, "g");
  openRegex.lastIndex = startIndex;
  const openMatch = openRegex.exec(text);
  if (!openMatch) {
    return null;
  }
  const tokenRegex = new RegExp(`<(/?)${tag}\\b[^>]*>`, "g");
  tokenRegex.lastIndex = openMatch.index;
  let depth = 0;
  let tokenMatch;
  while ((tokenMatch = tokenRegex.exec(text))) {
    depth += tokenMatch[1] === "/" ? -1 : 1;
    if (depth === 0) {
      return text.slice(openMatch.index, tokenRegex.lastIndex);
    }
  }
  return null;
}

function findDirectChildTagBlock(parentBlock, childTag, occurrence = 0) {
  const content = getInnerXml(parentBlock);
  const tagRegex = /<\/?([A-Za-z0-9_.:-]+)\b[^>]*\/?>/g;
  let depth = 0;
  let seen = 0;
  let match;
  while ((match = tagRegex.exec(content))) {
    const token = match[0];
    const tagName = match[1];
    const isClosing = token.startsWith("</");
    const isSelfClosing = token.endsWith("/>");
    if (!isClosing && depth === 0 && tagName === childTag) {
      if (seen === occurrence) {
        return findMatchingTagBlock(content, childTag, match.index);
      }
      seen += 1;
    }
    if (!isSelfClosing) {
      depth += isClosing ? -1 : 1;
    }
  }
  return null;
}

function formatTimecodeString(frameNumber, fps) {
  const safeFps = Math.max(Number(fps) || 25, 1);
  const frame = Math.max(Number(frameNumber) || 0, 0);
  const hours = Math.floor(frame / (safeFps * 60 * 60));
  const minutes = Math.floor(frame / (safeFps * 60)) % 60;
  const seconds = Math.floor(frame / safeFps) % 60;
  const frames = frame % safeFps;
  return [hours, minutes, seconds, frames].map((value) => String(value).padStart(2, "0")).join(":");
}

function parseObjectMap(xml, tagName, keyAttr) {
  const map = new Map();
  const regex = new RegExp(
    `<${tagName}\\b[^>]*${keyAttr}="([^"]+)"[^>]*>[\\s\\S]*?<\\/${tagName}>`,
    "g"
  );
  let match;
  while ((match = regex.exec(xml))) {
    map.set(match[1], match[0]);
  }
  return map;
}

function parseMaybeInt(value) {
  if (value === null || value === undefined || value === "") {
    return null;
  }
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function getSequenceObjectRefs(sequenceBlock) {
  const trackGroupRefs = [];
  const trackGroupRegex =
    /<TrackGroup Version="1" Index="\d+">[\s\S]*?<Second ObjectRef="([^"]+)"\/>[\s\S]*?<\/TrackGroup>/g;
  let match;
  while ((match = trackGroupRegex.exec(sequenceBlock))) {
    trackGroupRefs.push(match[1]);
  }
  return { trackGroupRefs };
}

function parseTrackBlock(block) {
  const trackMeta = block.match(/<Track Version="3">([\s\S]*?)<\/Track>/);
  const meta = trackMeta ? trackMeta[1] : "";
  const audioTrackMeta = block.match(/<AudioTrack Version="11">([\s\S]*?)<\/AudioTrack>/);
  const audioMeta = audioTrackMeta ? audioTrackMeta[1] : "";
  const clipItemsSection = block.match(/<ClipItems Version="3">([\s\S]*?)<\/ClipItems>/);
  const clipItemsBlock = clipItemsSection ? clipItemsSection[1] : "";
  return {
    rawMeta: meta,
    rawAudioMeta: audioMeta,
    index: Number(extractTag(meta, "Index") || -1),
    id: extractTag(meta, "ID"),
    muted: extractTag(meta, "IsMuted") === "true",
    locked: extractTag(meta, "IsLocked") === "true",
    syncLocked: extractTag(meta, "IsSyncLocked") === "true",
    targeted: /<MZ\.TrackTargeted>1<\/MZ\.TrackTargeted>/.test(meta),
    sourceTrackNumber: parseMaybeInt(extractTag(meta, "MZ.SourceTrackNumber")),
    sourceTrackState: parseMaybeInt(extractTag(meta, "MZ.SourceTrackState")),
    audioKeyframeStyle: parseMaybeInt(extractTag(meta, "TL.SQTrackAudioKeyframeStyle")),
    expandedHeight: parseMaybeInt(extractTag(meta, "TL.SQTrackExpandedHeight")),
    expanded: parseMaybeInt(extractTag(meta, "TL.SQTrackExpanded")),
    shy: parseMaybeInt(extractTag(meta, "TL.SQTrackShy")),
    pannerCurrentValue: extractTag(meta, "PannerCurrentValue"),
    pannerIsInverted: extractTag(meta, "PannerIsInverted"),
    pannerStartKeyframe: extractTag(meta, "PannerStartKeyframe"),
    currentExplodedTrackIndex: extractTag(meta, "currentExplodedTrackIndex"),
    totalExplodedTrackCount: extractTag(meta, "totalExplodedTrackCount"),
    premiereTrackType: extractTag(meta, "premiereTrackType"),
    audioAssign: parseMaybeInt(extractTag(audioMeta, "Assign")),
    audioChannelType: parseMaybeInt(extractTag(audioMeta, "ChannelType")),
    audioSubType: parseMaybeInt(extractTag(audioMeta, "SubType")),
    audioAutomationMode: parseMaybeInt(extractTag(audioMeta, "AutomationMode")),
    recordChannel: parseMaybeInt(extractTag(block, "RecordChannel")),
    itemRefs: extractAllObjectRefs(clipItemsBlock, "TrackItem"),
  };
}

function parseTrackItemBlock(block) {
  const itemBlockMatch = block.match(/<TrackItem Version="3">([\s\S]*?)<\/TrackItem>/);
  const itemBlock = itemBlockMatch ? itemBlockMatch[1] : "";
  return {
    startTicks: Number(extractTag(itemBlock, "Start") || 0),
    endTicks: Number(extractTag(itemBlock, "End") || 0),
    subClipRef: extractObjectRef(block, "SubClip"),
    muted: extractTag(block, "IsMuted") === "true",
  };
}

function parseClipBlock(block) {
  const clipBlockMatch = block.match(/<Clip Version="18">([\s\S]*?)<\/Clip>/);
  const clipBlock = clipBlockMatch ? clipBlockMatch[1] : "";
  return {
    sourceRef: extractObjectRef(clipBlock, "Source"),
    clipId: extractTag(clipBlock, "ClipID"),
    inTicks: Number(extractTag(clipBlock, "InPoint") || 0),
    outTicks: Number(extractTag(clipBlock, "OutPoint") || 0),
  };
}

function parseMediaSourceBlock(block) {
  return {
    mediaUid: extractObjectURef(block, "Media"),
    originalDurationTicks: Number(extractTag(block, "OriginalDuration") || 0),
  };
}

function parseMediaBlock(block) {
  return {
    audioStreamRef: extractObjectRef(block, "AudioStream"),
    videoStreamRef: extractObjectRef(block, "VideoStream"),
    title: extractTag(block, "Title") || extractTag(block, "FilePath") || "",
    filePath: extractTag(block, "ActualMediaFilePath") || extractTag(block, "FilePath") || "",
    relativePath: extractTag(block, "RelativePath") || "",
    startTicks: Number(extractTag(block, "Start") || 0),
    alternateStartTicks: Number(extractTag(block, "AlternateStart") || 0),
    useAlternateStart: extractTag(block, "UseAlternateStart") === "true",
    infinite: extractTag(block, "Infinite") === "true",
  };
}

function parseVideoStreamBlock(block) {
  return {
    frameRateTicks: Number(extractTag(block, "FrameRate") || 0),
    durationTicks: Number(extractTag(block, "Duration") || 0),
    frameRect: extractTag(block, "FrameRect") || "0,0,1920,1080",
  };
}

function parseAudioStreamBlock(block) {
  const layout = extractTag(block, "AudioChannelLayout") || "";
  return {
    frameRateTicks: Number(extractTag(block, "FrameRate") || 0),
    durationTicks: Number(extractTag(block, "Duration") || 0),
    channelCount: countAudioChannels(layout),
  };
}

function parseSubClipBlock(block) {
  return {
    clipRef: extractObjectRef(block, "Clip"),
    masterClipUid: extractObjectURef(block, "MasterClip"),
    name: extractTag(block, "Name") || "",
  };
}

function getFrameRectParts(frameRect) {
  const parts = frameRect.split(",").map((part) => Number(part.trim()));
  return {
    width: parts[2] || 1920,
    height: parts[3] || 1080,
  };
}

function ensureDir(dirPath) {
  fs.mkdirSync(dirPath, { recursive: true });
}

function safeStatSize(filePath) {
  try {
    return fs.statSync(filePath).size;
  } catch (_error) {
    return null;
  }
}

function destinationPathForSource(destRoot, sourcePath, preserveStructure) {
  if (preserveStructure) {
    const relative = sourcePath.replace(/^\/+/, "");
    return path.join(destRoot, relative);
  }
  return path.join(destRoot, path.basename(sourcePath));
}

function splitPathSegments(filePath) {
  return String(filePath || "")
    .split(/[\\/]+/)
    .filter(Boolean);
}

function containsRenameFolder(filePath) {
  return splitPathSegments(filePath).some((part) => part.toLowerCase().includes("rename"));
}

function getManifestItemStatus(item) {
  if (item.missing) {
    return "missing";
  }
  if (item.filteredRename) {
    return "filtered_rename";
  }
  if (item.selected) {
    return "selected";
  }
  return "normal";
}

function getPremiereTrackType(track) {
  if (track.premiereTrackType) {
    return track.premiereTrackType;
  }
  return "Stereo";
}

function getTrackExpandedHeight(track, fallback = 25) {
  return Number.isFinite(track.expandedHeight) ? track.expandedHeight : fallback;
}

function getTrackExpanded(track) {
  return Number.isFinite(track.expanded) ? track.expanded : 0;
}

function getTrackShy(track) {
  return Number.isFinite(track.shy) ? track.shy : 0;
}

function renderAudioOutputs(channelCount) {
  const safeChannelCount = Math.max(Number(channelCount) || 2, 1);
  const lines = [];
  lines.push(`${"\t".repeat(4)}<outputs>`);
  if (safeChannelCount === 2) {
    for (let index = 1; index <= 2; index += 1) {
      lines.push(`${"\t".repeat(5)}<group>`);
      lines.push(`${"\t".repeat(6)}<index>${index}</index>`);
      lines.push(`${"\t".repeat(6)}<numchannels>1</numchannels>`);
      lines.push(`${"\t".repeat(6)}<downmix>0</downmix>`);
      lines.push(`${"\t".repeat(6)}<channel>`);
      lines.push(`${"\t".repeat(7)}<index>${index}</index>`);
      lines.push(`${"\t".repeat(6)}</channel>`);
      lines.push(`${"\t".repeat(5)}</group>`);
    }
    lines.push(`${"\t".repeat(4)}</outputs>`);
    return lines.join("\n");
  }
  lines.push(`${"\t".repeat(5)}<group>`);
  lines.push(`${"\t".repeat(6)}<index>1</index>`);
  lines.push(`${"\t".repeat(6)}<numchannels>${safeChannelCount}</numchannels>`);
  lines.push(`${"\t".repeat(6)}<downmix>0</downmix>`);
  for (let index = 1; index <= safeChannelCount; index += 1) {
    lines.push(`${"\t".repeat(6)}<channel>`);
    lines.push(`${"\t".repeat(7)}<index>${index}</index>`);
    lines.push(`${"\t".repeat(6)}</channel>`);
  }
  lines.push(`${"\t".repeat(5)}</group>`);
  lines.push(`${"\t".repeat(4)}</outputs>`);
  return lines.join("\n");
}

function getDefaultPannerStartKeyframe() {
  return "-91445760000000000,0.5,0,0,0,0,0,0";
}

function parseTemplateClipItemsIntoMap(block, targetMap) {
  if (!block) {
    return;
  }
  const clipRegex = /<clipitem\b([^>]*)>([\s\S]*?)<\/clipitem>/g;
  let clipMatch;
  while ((clipMatch = clipRegex.exec(block))) {
    const clipBody = clipMatch[2];
    const name = extractTag(clipBody, "name") || "";
    const start = extractTag(clipBody, "start") || "";
    const end = extractTag(clipBody, "end") || "";
    const inPoint = extractTag(clipBody, "in") || "";
    const outPoint = extractTag(clipBody, "out") || "";
    const duration = extractTag(clipBody, "duration") || "";
    const signature = [name, start, end, inPoint, outPoint].join("|");

    const labelsMatch = clipBody.match(/<labels>[\s\S]*?<\/labels>/);
    const markers = clipBody.match(/<marker>[\s\S]*?<\/marker>/g) || [];
    if (labelsMatch || markers.length > 0 || duration) {
      targetMap.set(signature, {
        duration,
        labelsRaw: labelsMatch ? labelsMatch[0] : "",
        markersRaw: markers,
      });
    }

    const fileBlockMatch = clipBody.match(/<file\b[^>]*>([\s\S]*?)<\/file>/);
    if (!fileBlockMatch) {
      continue;
    }
  }
}

function parseReferenceXmeml(referenceXml) {
  const template = {
    audioNumOutputChannels: null,
    audioOutputsBlock: null,
    audioTrackTemplates: [],
    filePathUrlByPath: new Map(),
    fileDurationByPath: new Map(),
    fileTimecodeByPath: new Map(),
    clipExtrasByType: {
      video: new Map(),
      audio: new Map(),
    },
  };

  const sequenceBlock = findMatchingTagBlock(referenceXml, "sequence");
  if (!sequenceBlock) {
    return template;
  }
  const mediaBlock = findDirectChildTagBlock(sequenceBlock, "media");
  if (!mediaBlock) {
    return template;
  }
  const videoBlock = findDirectChildTagBlock(mediaBlock, "video");
  const audioBlock = findDirectChildTagBlock(mediaBlock, "audio");
  if (!videoBlock && !audioBlock) {
    return template;
  }

  if (audioBlock) {
    template.audioNumOutputChannels = extractTag(audioBlock, "numOutputChannels");
    const outputsMatch = audioBlock.match(/<outputs>[\s\S]*?<\/outputs>/);
    template.audioOutputsBlock = outputsMatch ? outputsMatch[0] : null;

    const trackRegex = /<track\b([^>]*)>([\s\S]*?)<\/track>/g;
    let trackMatch;
    while ((trackMatch = trackRegex.exec(audioBlock))) {
      const attrs = trackMatch[1];
      const body = trackMatch[2];
      if (!attrs.includes("premiereTrackType=")) {
        continue;
      }
      const outputchannelindex = extractTag(body, "outputchannelindex");
      template.audioTrackTemplates.push({
        attrs,
        outputchannelindex,
      });
    }
  }

  for (const [trackType, block] of [
    ["video", videoBlock],
    ["audio", audioBlock],
  ]) {
    if (!block) {
      continue;
    }
    parseTemplateClipItemsIntoMap(block, template.clipExtrasByType[trackType]);

    const clipRegex = /<clipitem\b([^>]*)>([\s\S]*?)<\/clipitem>/g;
    let clipMatch;
    while ((clipMatch = clipRegex.exec(block))) {
      const clipBody = clipMatch[2];
      const fileBlockMatch = clipBody.match(/<file\b[^>]*>([\s\S]*?)<\/file>/);
      if (!fileBlockMatch) {
        continue;
      }
      const fileBlock = fileBlockMatch[0];
      const pathurl = extractTag(fileBlock, "pathurl");
      if (!pathurl) {
        continue;
      }
      const normalizedPath = normalizePathForLookup(decodeURI(pathurl.replace(/^file:\/\/localhost/, "")));
      template.filePathUrlByPath.set(normalizedPath, pathurl);
      const fileDuration = extractTag(fileBlock, "duration");
      if (fileDuration) {
        template.fileDurationByPath.set(normalizedPath, fileDuration);
      }
      const timecodeMatch = fileBlock.match(/<timecode>[\s\S]*?<\/timecode>/);
      if (timecodeMatch) {
        template.fileTimecodeByPath.set(normalizedPath, timecodeMatch[0]);
      }
    }
  }

  return template;
}

class PremiereProjectTool {
  constructor(projectPath) {
    this.projectPath = projectPath;
    this.xml = this.readProjectXml(projectPath);
    this.maps = {
      sequences: parseObjectMap(this.xml, "Sequence", "ObjectUID"),
      masterClips: parseObjectMap(this.xml, "MasterClip", "ObjectUID"),
      videoTrackGroups: parseObjectMap(this.xml, "VideoTrackGroup", "ObjectID"),
      audioTrackGroups: parseObjectMap(this.xml, "AudioTrackGroup", "ObjectID"),
      videoClipTracks: parseObjectMap(this.xml, "VideoClipTrack", "ObjectUID"),
      audioClipTracks: parseObjectMap(this.xml, "AudioClipTrack", "ObjectUID"),
      videoTrackItems: parseObjectMap(this.xml, "VideoClipTrackItem", "ObjectID"),
      audioTrackItems: parseObjectMap(this.xml, "AudioClipTrackItem", "ObjectID"),
      subClips: parseObjectMap(this.xml, "SubClip", "ObjectID"),
      videoClips: parseObjectMap(this.xml, "VideoClip", "ObjectID"),
      audioClips: parseObjectMap(this.xml, "AudioClip", "ObjectID"),
      videoMediaSources: parseObjectMap(this.xml, "VideoMediaSource", "ObjectID"),
      audioMediaSources: parseObjectMap(this.xml, "AudioMediaSource", "ObjectID"),
      videoSequenceSources: parseObjectMap(this.xml, "VideoSequenceSource", "ObjectID"),
      audioSequenceSources: parseObjectMap(this.xml, "AudioSequenceSource", "ObjectID"),
      media: parseObjectMap(this.xml, "Media", "ObjectUID"),
      videoStreams: parseObjectMap(this.xml, "VideoStream", "ObjectID"),
      audioStreams: parseObjectMap(this.xml, "AudioStream", "ObjectID"),
    };
    this.mediaMetaCache = new Map();
    this.referenceTemplateCache = new Map();
  }

  readProjectXml(projectPath) {
    const buffer = fs.readFileSync(projectPath);
    try {
      return zlib.gunzipSync(buffer).toString("utf8");
    } catch (error) {
      return buffer.toString("utf8");
    }
  }

  getReferenceTemplate(referenceXmlPath) {
    if (!referenceXmlPath) {
      return null;
    }
    const resolvedPath = path.resolve(referenceXmlPath);
    if (this.referenceTemplateCache.has(resolvedPath)) {
      return this.referenceTemplateCache.get(resolvedPath);
    }
    const xml = fs.readFileSync(resolvedPath, "utf8");
    const template = parseReferenceXmeml(xml);
    this.referenceTemplateCache.set(resolvedPath, template);
    return template;
  }

  getClipBlockByRef(clipRef) {
    return this.maps.videoClips.get(clipRef) || this.maps.audioClips.get(clipRef) || null;
  }

  listSequences() {
    const results = [];
    const seen = new Set();
    for (const [masterClipUid, masterBlock] of this.maps.masterClips.entries()) {
      const clipRefs = extractAllObjectRefs(masterBlock, "Clip");
      const preferredClipRef =
        clipRefs.find((ref) => this.maps.videoClips.has(ref)) ||
        clipRefs.find((ref) => this.maps.audioClips.has(ref));
      if (!preferredClipRef) {
        continue;
      }
      const clipBlock = this.getClipBlockByRef(preferredClipRef);
      const parsedClip = parseClipBlock(clipBlock);
      const sourceBlock =
        this.maps.videoSequenceSources.get(parsedClip.sourceRef) ||
        this.maps.audioSequenceSources.get(parsedClip.sourceRef);
      if (!sourceBlock) {
        continue;
      }
      const sequenceUid = extractObjectURef(sourceBlock, "Sequence");
      if (!sequenceUid || seen.has(sequenceUid)) {
        continue;
      }
      seen.add(sequenceUid);
      const sequenceBlock = this.maps.sequences.get(sequenceUid);
      results.push({
        uid: sequenceUid,
        name: extractTag(sequenceBlock || "", "Name") || extractTag(masterBlock, "Name") || sequenceUid,
        masterClipUid,
      });
    }
    results.sort((a, b) => a.name.localeCompare(b.name, "zh-Hans-CN"));
    return results;
  }

  getSequenceContext(sequenceUid) {
    const sequenceBlock = this.maps.sequences.get(sequenceUid);
    if (!sequenceBlock) {
      throw new Error(`未找到序列: ${sequenceUid}`);
    }
    const sequenceName = extractTag(sequenceBlock, "Name") || sequenceUid;
    const { trackGroupRefs } = getSequenceObjectRefs(sequenceBlock);
    const videoTrackGroupBlock = this.maps.videoTrackGroups.get(trackGroupRefs[0]);
    const audioTrackGroupBlock = this.maps.audioTrackGroups.get(trackGroupRefs[1]);
    if (!videoTrackGroupBlock || !audioTrackGroupBlock) {
      throw new Error(`序列缺少视频或音频轨道组: ${sequenceName}`);
    }

    const sequenceTicksPerFrame = Number(extractTag(videoTrackGroupBlock, "FrameRate") || 10160640000);
    const sequenceFps = getFrameRateFromTicks(sequenceTicksPerFrame) || 25;
    const frameRect = getFrameRectParts(extractTag(videoTrackGroupBlock, "FrameRect") || "0,0,1920,1080");
    const audioGroupFrameRateTicks = Number(extractTag(audioTrackGroupBlock, "FrameRate") || 5292000);
    const audioSampleRate = getFrameRateFromTicks(audioGroupFrameRateTicks) || 48000;
    const audioOutputChannels = Number(extractTag(audioTrackGroupBlock, "NumAdaptiveChannels") || 2);
    const videoTrackUids = extractAllObjectURefs(videoTrackGroupBlock, "Track");
    const audioTrackUids = extractAllObjectURefs(audioTrackGroupBlock, "Track");

    const videoTracks = videoTrackUids.map((uid, index) => {
      const block = this.maps.videoClipTracks.get(uid) || "";
      const parsed = parseTrackBlock(block);
      const itemRefs = parsed.itemRefs.filter((ref) => this.maps.videoTrackItems.has(ref));
      return {
        uid,
        mediatype: "video",
        exportIndex: index + 1,
        itemRefs,
        ...parsed,
      };
    });

    const audioTracks = audioTrackUids.map((uid, index) => {
      const block = this.maps.audioClipTracks.get(uid) || "";
      const parsed = parseTrackBlock(block);
      const itemRefs = parsed.itemRefs.filter((ref) => this.maps.audioTrackItems.has(ref));
      return {
        uid,
        mediatype: "audio",
        exportIndex: index + 1,
        itemRefs,
        ...parsed,
      };
    });

    let originalDurationFrames = 0;
    for (const track of [...videoTracks, ...audioTracks]) {
      for (const trackItemRef of track.itemRefs) {
        const trackItemBlock =
          track.mediatype === "video"
            ? this.maps.videoTrackItems.get(trackItemRef)
            : this.maps.audioTrackItems.get(trackItemRef);
        if (!trackItemBlock) {
          continue;
        }
        const parsedTrackItem = parseTrackItemBlock(trackItemBlock);
        originalDurationFrames = Math.max(
          originalDurationFrames,
          roundFrames(parsedTrackItem.endTicks, sequenceTicksPerFrame)
        );
      }
    }

    return {
      sequenceUid,
      sequenceName,
      sequenceBlock,
      sequenceTicksPerFrame,
      sequenceFps,
      frameRect,
      audioSampleRate,
      audioOutputChannels,
      videoTracks,
      audioTracks,
      originalDurationFrames,
    };
  }

  resolveMediaMeta(subClip, context) {
    const cacheKey = `${subClip.masterClipUid}:${subClip.clipRef}`;
    if (this.mediaMetaCache.has(cacheKey)) {
      return this.mediaMetaCache.get(cacheKey);
    }

    const masterBlock = this.maps.masterClips.get(subClip.masterClipUid);
    if (!masterBlock) {
      throw new Error(`缺少 MasterClip: ${subClip.masterClipUid}`);
    }

    let clipBlock = this.getClipBlockByRef(subClip.clipRef);
    if (!clipBlock) {
      const fallbackClipRef = extractAllObjectRefs(masterBlock, "Clip").find((ref) => this.getClipBlockByRef(ref));
      clipBlock = fallbackClipRef ? this.getClipBlockByRef(fallbackClipRef) : null;
    }
    if (!clipBlock) {
      throw new Error(`MasterClip 未找到源 Clip: ${subClip.masterClipUid}`);
    }

    const parsedClip = parseClipBlock(clipBlock);
    const mediaSourceBlock =
      this.maps.videoMediaSources.get(parsedClip.sourceRef) ||
      this.maps.audioMediaSources.get(parsedClip.sourceRef);

    let meta;
    if (mediaSourceBlock) {
      const parsedMediaSource = parseMediaSourceBlock(mediaSourceBlock);
      const mediaBlock = this.maps.media.get(parsedMediaSource.mediaUid);
      if (!mediaBlock) {
        throw new Error(`缺少 Media: ${parsedMediaSource.mediaUid}`);
      }
      const parsedMedia = parseMediaBlock(mediaBlock);
      const videoStreamBlock = parsedMedia.videoStreamRef
        ? this.maps.videoStreams.get(parsedMedia.videoStreamRef)
        : null;
      const audioStreamBlock = parsedMedia.audioStreamRef
        ? this.maps.audioStreams.get(parsedMedia.audioStreamRef)
        : null;
      const parsedVideoStream = videoStreamBlock ? parseVideoStreamBlock(videoStreamBlock) : null;
      const parsedAudioStream = audioStreamBlock ? parseAudioStreamBlock(audioStreamBlock) : null;
      const sourceFrameRateTicks = parsedVideoStream?.frameRateTicks || 0;
      const sourceFps = getFrameRateFromTicks(sourceFrameRateTicks) || context.sequenceFps;
      const audioSampleRate = parsedAudioStream?.frameRateTicks
        ? getFrameRateFromTicks(parsedAudioStream.frameRateTicks)
        : 48000;
      const sourceDurationFrames =
        parsedVideoStream && parsedVideoStream.durationTicks
          ? roundFrames(parsedVideoStream.durationTicks, parsedVideoStream.frameRateTicks)
          : parsedAudioStream && parsedAudioStream.durationTicks
          ? roundFrames(parsedAudioStream.durationTicks, context.sequenceTicksPerFrame)
          : roundFrames(parsedMediaSource.originalDurationTicks, context.sequenceTicksPerFrame);

      meta = {
        kind: "media",
        masterClipUid: subClip.masterClipUid,
        masterClipName: extractTag(masterBlock, "Name") || parsedMedia.title || "",
        mediaUid: parsedMediaSource.mediaUid,
        fileKey: `media:${parsedMediaSource.mediaUid}`,
        path: parsedMedia.filePath,
        title: parsedMedia.title || path.basename(parsedMedia.filePath || ""),
        sourceFps,
        sourceFrameRateTicks,
        sourceDurationFrames,
        width: parsedVideoStream
          ? getFrameRectParts(parsedVideoStream.frameRect).width
          : context.frameRect.width,
        height: parsedVideoStream
          ? getFrameRectParts(parsedVideoStream.frameRect).height
          : context.frameRect.height,
        audioSampleRate,
        audioChannelCount: parsedAudioStream?.channelCount || 0,
        mediaStartTicks: parsedMedia.useAlternateStart ? parsedMedia.alternateStartTicks : parsedMedia.startTicks,
        hasVideo: Boolean(parsedVideoStream),
        hasAudio: Boolean(parsedAudioStream),
      };
    } else {
      const sequenceSourceBlock =
        this.maps.videoSequenceSources.get(parsedClip.sourceRef) ||
        this.maps.audioSequenceSources.get(parsedClip.sourceRef);
      if (!sequenceSourceBlock) {
        throw new Error(`缺少 MediaSource/SequenceSource: ${parsedClip.sourceRef}`);
      }
      const nestedSequenceUid = extractObjectURef(sequenceSourceBlock, "Sequence");
      const nestedSequenceBlock = this.maps.sequences.get(nestedSequenceUid);
      const nestedSequenceName =
        (nestedSequenceBlock && extractTag(nestedSequenceBlock, "Name")) ||
        extractTag(masterBlock, "Name") ||
        "Nested Sequence";

      meta = {
        kind: "sequence",
        masterClipUid: subClip.masterClipUid,
        masterClipName: nestedSequenceName,
        nestedSequenceUid,
        fileKey: `sequence:${nestedSequenceUid}`,
        path: "",
        title: nestedSequenceName,
        sourceFps: context.sequenceFps,
        sourceFrameRateTicks: context.sequenceTicksPerFrame,
        sourceDurationFrames: null,
        width: context.frameRect.width,
        height: context.frameRect.height,
        audioSampleRate: 48000,
        audioChannelCount: 2,
        mediaStartTicks: 0,
        hasVideo: true,
        hasAudio: this.maps.audioSequenceSources.has(parsedClip.sourceRef),
      };
    }

    this.mediaMetaCache.set(cacheKey, meta);
    return meta;
  }

  isAdjustmentLayerEntry(entry) {
    if (entry.mediaMeta.kind !== "media") {
      return false;
    }
    if (entry.mediaMeta.path) {
      return false;
    }
    const nameBlob = [entry.subClip.name, entry.mediaMeta.title, entry.mediaMeta.masterClipName]
      .filter(Boolean)
      .join(" ");
    return ADJUSTMENT_LAYER_RE.test(nameBlob);
  }

  shouldSkipEntry(entry, options) {
    if (options.skipNested && entry.mediaMeta.kind === "sequence") {
      return "nested_sequence";
    }
    if (options.skipAdjustmentLayers && this.isAdjustmentLayerEntry(entry)) {
      return "adjustment_layer";
    }
    return null;
  }

  getAudioSourceTrackIndex(track) {
    return Number.isFinite(track.sourceTrackNumber) ? track.sourceTrackNumber + 1 : 1;
  }

  getEntryAudioSourceTrackIndex(entry) {
    if (!entry.mediaMeta.hasVideo) {
      return 1;
    }
    const trackIndex = this.getAudioSourceTrackIndex(entry.track);
    const channelCount = Math.max(entry.mediaMeta.audioChannelCount || 0, 1);
    return Math.min(Math.max(trackIndex, 1), channelCount);
  }

  buildClipEntry(context, track, trackItemRef, trackType, options) {
    const trackItemBlock =
      trackType === "video"
        ? this.maps.videoTrackItems.get(trackItemRef)
        : this.maps.audioTrackItems.get(trackItemRef);
    if (!trackItemBlock) {
      return null;
    }
    const parsedTrackItem = parseTrackItemBlock(trackItemBlock);
    const subClipBlock = this.maps.subClips.get(parsedTrackItem.subClipRef);
    if (!subClipBlock) {
      return null;
    }
    const subClip = parseSubClipBlock(subClipBlock);
    const sourceClipBlock = this.getClipBlockByRef(subClip.clipRef);
    if (!sourceClipBlock) {
      return null;
    }
    const sourceClip = parseClipBlock(sourceClipBlock);
    const mediaMeta = this.resolveMediaMeta(subClip, context);

    const startFrames = roundFrames(parsedTrackItem.startTicks, context.sequenceTicksPerFrame);
    const endFrames = roundFrames(parsedTrackItem.endTicks, context.sequenceTicksPerFrame);
    const timelineClipTicksPerFrame =
      trackType === "video" ? context.sequenceTicksPerFrame : mediaMeta.sourceFrameRateTicks || context.sequenceTicksPerFrame;
    const inFrames = roundFrames(sourceClip.inTicks, timelineClipTicksPerFrame);
    const outFrames = roundFrames(sourceClip.outTicks, timelineClipTicksPerFrame);
    const durationFrames = Math.max(outFrames - inFrames, endFrames - startFrames, 0);

    const entry = {
      trackType,
      track,
      trackItemRef,
      parsedTrackItem,
      subClip,
      sourceClip,
      mediaMeta,
      startFrames,
      endFrames,
      inFrames,
      outFrames,
      durationFrames,
      audioSourceTrackIndex: null,
    };
    if (trackType === "audio") {
      entry.audioSourceTrackIndex = this.getEntryAudioSourceTrackIndex(entry);
    }
    entry.skipReason = this.shouldSkipEntry(entry, options);
    entry.linkKey = [
      subClip.masterClipUid,
      startFrames,
      endFrames,
      inFrames,
      outFrames,
    ].join("|");
    return entry;
  }

  buildExportPlan(sequenceUid, exportOptions = {}) {
    const options = { ...DEFAULT_XML_OPTIONS, ...exportOptions };
    const context = this.getSequenceContext(sequenceUid);
    const plan = {
      context,
      options,
      sequenceDurationFrames: context.originalDurationFrames,
      sequenceDurationTicks: context.originalDurationFrames * context.sequenceTicksPerFrame,
      videoTracks: [],
      audioTracks: [],
      skipped: {
        nestedSequences: 0,
        adjustmentLayers: 0,
      },
    };

    const pendingVideoTracks = [];
    for (const track of context.videoTracks) {
      const entries = [];
      for (const trackItemRef of track.itemRefs) {
        const entry = this.buildClipEntry(context, track, trackItemRef, "video", options);
        if (!entry) {
          continue;
        }
        if (entry.skipReason === "nested_sequence") {
          plan.skipped.nestedSequences += 1;
          continue;
        }
        if (entry.skipReason === "adjustment_layer") {
          plan.skipped.adjustmentLayers += 1;
          continue;
        }
        entries.push(entry);
      }
      pendingVideoTracks.push({ track, entries });
    }

    const pendingAudioTracks = [];
    for (const track of context.audioTracks) {
      const entries = [];
      for (const trackItemRef of track.itemRefs) {
        const entry = this.buildClipEntry(context, track, trackItemRef, "audio", options);
        if (!entry) {
          continue;
        }
        if (entry.skipReason === "nested_sequence") {
          plan.skipped.nestedSequences += 1;
          continue;
        }
        if (entry.skipReason === "adjustment_layer") {
          plan.skipped.adjustmentLayers += 1;
          continue;
        }
        entries.push(entry);
      }
      pendingAudioTracks.push({ track, entries });
    }

    const videoTrackSource = options.preserveTrackLayout
      ? pendingVideoTracks
      : pendingVideoTracks.filter((trackPlan) => trackPlan.entries.length > 0);
    const audioTrackSource = options.preserveTrackLayout
      ? pendingAudioTracks
      : pendingAudioTracks.filter((trackPlan) => trackPlan.entries.length > 0);

    plan.videoTracks = videoTrackSource.map((trackPlan, index) => ({
      ...trackPlan,
      track: {
        ...trackPlan.track,
        exportIndex: index + 1,
      },
    }));
    plan.audioTracks = audioTrackSource.map((trackPlan, index) => ({
      ...trackPlan,
      track: {
        ...trackPlan.track,
        exportIndex: index + 1,
      },
    }));

    if (!options.preserveTrackLayout) {
      for (const trackPlan of [...plan.videoTracks, ...plan.audioTracks]) {
        trackPlan.track.itemRefs = trackPlan.entries.map((entry) => entry.trackItemRef);
      }
    }

    let clipItemCounter = 1;
    const linkGroups = new Map();
    for (const trackPlan of [...plan.videoTracks, ...plan.audioTracks]) {
      let clipIndex = 1;
      for (const entry of trackPlan.entries) {
        entry.trackindex = trackPlan.track.exportIndex;
        entry.clipindex = clipIndex++;
        entry.clipItemId = `clipitem-${clipItemCounter++}`;
        if (!linkGroups.has(entry.linkKey)) {
          linkGroups.set(entry.linkKey, []);
        }
        linkGroups.get(entry.linkKey).push(entry);
      }
    }

    for (const entries of linkGroups.values()) {
      const mediaTypes = new Set(entries.map((entry) => entry.trackType));
      const canLink = entries.length >= 2 && mediaTypes.size >= 2;
      if (!canLink) {
        for (const entry of entries) {
          entry.linkEntries = [];
        }
        continue;
      }
      for (const entry of entries) {
        entry.linkEntries = entries;
      }
    }

    return plan;
  }

  renderFileBlock(entry, context, state, forceReferenceOnly = false, referenceTemplate = null) {
    const fileId = state.getFileId(entry.mediaMeta.fileKey);
    if (forceReferenceOnly || state.fileBlockRendered.has(fileId)) {
      return `${"\t".repeat(6)}<file id="${fileId}"/>`;
    }
    state.fileBlockRendered.add(fileId);

    const normalizedPath = normalizePathForLookup(entry.mediaMeta.path);
    const referenceFileDuration = normalizedPath
      ? referenceTemplate?.fileDurationByPath.get(normalizedPath)
      : null;
    const clipDurationFrames =
      referenceFileDuration || entry.durationFrames || Math.max(entry.endFrames - entry.startFrames, 0);
    const sourceFrameForTimecode = floorFrames(entry.mediaMeta.mediaStartTicks || 0, context.sequenceTicksPerFrame);
    const lines = [];
    lines.push(`${"\t".repeat(6)}<file id="${fileId}">`);
    lines.push(
      `${"\t".repeat(7)}<name>${xmlEscape(
        path.basename(entry.mediaMeta.title || entry.mediaMeta.masterClipName || "media")
      )}</name>`
    );
    if (entry.mediaMeta.path) {
      const templatePathUrl = referenceTemplate?.filePathUrlByPath.get(normalizedPath);
      lines.push(
        `${"\t".repeat(7)}<pathurl>${xmlEscape(templatePathUrl || pathToLowercasePathUrl(entry.mediaMeta.path))}</pathurl>`
      );
    }
    lines.push(`${"\t".repeat(7)}<rate>`);
    lines.push(
      `${"\t".repeat(8)}<timebase>${
        entry.mediaMeta.hasVideo ? entry.mediaMeta.sourceFps : context.sequenceFps
      }</timebase>`
    );
    lines.push(`${"\t".repeat(8)}<ntsc>FALSE</ntsc>`);
    lines.push(`${"\t".repeat(7)}</rate>`);
    lines.push(
      `${"\t".repeat(7)}<duration>${
        entry.mediaMeta.hasVideo ? entry.mediaMeta.sourceDurationFrames || clipDurationFrames : clipDurationFrames
      }</duration>`
    );
    if (entry.mediaMeta.mediaStartTicks) {
      const templateTimecode = referenceTemplate?.fileTimecodeByPath.get(normalizedPath);
      if (templateTimecode) {
        lines.push(`${"\t".repeat(7)}${templateTimecode}`);
      } else {
        lines.push(`${"\t".repeat(7)}<timecode>`);
        lines.push(`${"\t".repeat(8)}<rate>`);
        lines.push(`${"\t".repeat(9)}<timebase>${context.sequenceFps}</timebase>`);
        lines.push(`${"\t".repeat(9)}<ntsc>FALSE</ntsc>`);
        lines.push(`${"\t".repeat(8)}</rate>`);
        lines.push(`${"\t".repeat(8)}<string>${formatTimecodeString(sourceFrameForTimecode, context.sequenceFps)}</string>`);
        lines.push(`${"\t".repeat(8)}<frame>${sourceFrameForTimecode}</frame>`);
        lines.push(`${"\t".repeat(8)}<displayformat>NDF</displayformat>`);
        lines.push(`${"\t".repeat(7)}</timecode>`);
      }
    }
    lines.push(`${"\t".repeat(7)}<media>`);
    if (entry.mediaMeta.hasVideo) {
      lines.push(`${"\t".repeat(8)}<video>`);
      lines.push(`${"\t".repeat(9)}<samplecharacteristics>`);
      lines.push(`${"\t".repeat(10)}<rate>`);
      lines.push(`${"\t".repeat(11)}<timebase>${entry.mediaMeta.sourceFps}</timebase>`);
      lines.push(`${"\t".repeat(11)}<ntsc>FALSE</ntsc>`);
      lines.push(`${"\t".repeat(10)}</rate>`);
      lines.push(`${"\t".repeat(10)}<width>${entry.mediaMeta.width}</width>`);
      lines.push(`${"\t".repeat(10)}<height>${entry.mediaMeta.height}</height>`);
      lines.push(`${"\t".repeat(10)}<anamorphic>FALSE</anamorphic>`);
      lines.push(`${"\t".repeat(10)}<pixelaspectratio>square</pixelaspectratio>`);
      lines.push(`${"\t".repeat(10)}<fielddominance>none</fielddominance>`);
      lines.push(`${"\t".repeat(9)}</samplecharacteristics>`);
      lines.push(`${"\t".repeat(8)}</video>`);
    }
    if (entry.mediaMeta.hasAudio) {
      lines.push(`${"\t".repeat(8)}<audio>`);
      lines.push(`${"\t".repeat(9)}<samplecharacteristics>`);
      lines.push(`${"\t".repeat(10)}<depth>16</depth>`);
      lines.push(`${"\t".repeat(10)}<samplerate>${entry.mediaMeta.audioSampleRate || 48000}</samplerate>`);
      lines.push(`${"\t".repeat(9)}</samplecharacteristics>`);
      lines.push(
        `${"\t".repeat(9)}<channelcount>${Math.max(entry.mediaMeta.audioChannelCount || 0, 1)}</channelcount>`
      );
      if (!entry.mediaMeta.hasVideo && Math.max(entry.mediaMeta.audioChannelCount || 0, 1) === 1) {
        lines.push(`${"\t".repeat(9)}<audiochannel>`);
        lines.push(`${"\t".repeat(10)}<sourcechannel>1</sourcechannel>`);
        lines.push(`${"\t".repeat(9)}</audiochannel>`);
      }
      lines.push(`${"\t".repeat(8)}</audio>`);
    }
    lines.push(`${"\t".repeat(7)}</media>`);
    lines.push(`${"\t".repeat(6)}</file>`);
    return lines.join("\n");
  }

  renderLinks(entry) {
    if (!entry.linkEntries || entry.linkEntries.length < 2) {
      return [];
    }
    const lines = [];
    for (const linkedEntry of entry.linkEntries) {
      lines.push(`${"\t".repeat(6)}<link>`);
      lines.push(`${"\t".repeat(7)}<linkclipref>${linkedEntry.clipItemId}</linkclipref>`);
      lines.push(`${"\t".repeat(7)}<mediatype>${linkedEntry.trackType}</mediatype>`);
      lines.push(`${"\t".repeat(7)}<trackindex>${linkedEntry.trackindex}</trackindex>`);
      lines.push(`${"\t".repeat(7)}<clipindex>${linkedEntry.clipindex}</clipindex>`);
      if (linkedEntry.trackType === "audio") {
        lines.push(`${"\t".repeat(7)}<groupindex>1</groupindex>`);
      }
      lines.push(`${"\t".repeat(6)}</link>`);
    }
    return lines;
  }

  renderClipItem(entry, context, state, referenceTemplate = null) {
    const audioType =
      entry.trackType === "audio" && (entry.mediaMeta.audioChannelCount || 0) > 1
        ? ' premiereChannelType="stereo"'
        : entry.trackType === "audio"
        ? ' premiereChannelType="mono"'
        : "";

    const lines = [];
    lines.push(`${"\t".repeat(5)}<clipitem id="${entry.clipItemId}"${audioType}>`);
    lines.push(
      `${"\t".repeat(6)}<masterclipid>${state.getMasterClipId(entry.subClip.masterClipUid)}</masterclipid>`
    );
    lines.push(
      `${"\t".repeat(6)}<name>${xmlEscape(
        entry.subClip.name || entry.mediaMeta.masterClipName || entry.mediaMeta.title
      )}</name>`
    );
    const clipSignature = [
      entry.subClip.name || entry.mediaMeta.masterClipName || entry.mediaMeta.title,
      entry.startFrames,
      entry.endFrames,
      entry.inFrames,
      entry.outFrames,
    ].join("|");
    const clipExtras = referenceTemplate?.clipExtrasByType?.[entry.trackType]?.get(clipSignature);
    const clipDuration = clipExtras?.duration || entry.durationFrames;
    lines.push(`${"\t".repeat(6)}<enabled>${entry.parsedTrackItem.muted ? "FALSE" : "TRUE"}</enabled>`);
    lines.push(`${"\t".repeat(6)}<duration>${clipDuration}</duration>`);
    lines.push(`${"\t".repeat(6)}<rate>`);
    lines.push(`${"\t".repeat(7)}<timebase>${context.sequenceFps}</timebase>`);
    lines.push(`${"\t".repeat(7)}<ntsc>FALSE</ntsc>`);
    lines.push(`${"\t".repeat(6)}</rate>`);
    lines.push(`${"\t".repeat(6)}<start>${entry.startFrames}</start>`);
    lines.push(`${"\t".repeat(6)}<end>${entry.endFrames}</end>`);
    lines.push(`${"\t".repeat(6)}<in>${entry.inFrames}</in>`);
    lines.push(`${"\t".repeat(6)}<out>${entry.outFrames}</out>`);
    lines.push(
      `${"\t".repeat(6)}<pproTicksIn>${entry.inFrames * context.sequenceTicksPerFrame}</pproTicksIn>`
    );
    lines.push(
      `${"\t".repeat(6)}<pproTicksOut>${entry.outFrames * context.sequenceTicksPerFrame}</pproTicksOut>`
    );
    if (entry.trackType === "video") {
      lines.push(`${"\t".repeat(6)}<alphatype>none</alphatype>`);
      lines.push(`${"\t".repeat(6)}<pixelaspectratio>square</pixelaspectratio>`);
      lines.push(`${"\t".repeat(6)}<anamorphic>FALSE</anamorphic>`);
    }
    const isFirstUse = !state.fileBlockRendered.has(state.getFileId(entry.mediaMeta.fileKey));
    lines.push(this.renderFileBlock(entry, context, state, !isFirstUse, referenceTemplate));
    if (entry.trackType === "audio") {
      lines.push(`${"\t".repeat(6)}<sourcetrack>`);
      lines.push(`${"\t".repeat(7)}<mediatype>audio</mediatype>`);
      lines.push(`${"\t".repeat(7)}<trackindex>${entry.audioSourceTrackIndex}</trackindex>`);
      lines.push(`${"\t".repeat(6)}</sourcetrack>`);
    }
    if (clipExtras?.markersRaw?.length) {
      for (const markerRaw of clipExtras.markersRaw) {
        lines.push(`${"\t".repeat(7)}${markerRaw.trim()}`);
      }
    }
    lines.push(...this.renderLinks(entry));
    lines.push(`${"\t".repeat(6)}<logginginfo>`);
    lines.push(`${"\t".repeat(7)}<description></description>`);
    lines.push(`${"\t".repeat(7)}<scene></scene>`);
    lines.push(`${"\t".repeat(7)}<shottake></shottake>`);
    lines.push(`${"\t".repeat(7)}<lognote></lognote>`);
    lines.push(`${"\t".repeat(7)}<good></good>`);
    lines.push(`${"\t".repeat(7)}<originalvideofilename></originalvideofilename>`);
    lines.push(`${"\t".repeat(7)}<originalaudiofilename></originalaudiofilename>`);
    lines.push(`${"\t".repeat(6)}</logginginfo>`);
    lines.push(`${"\t".repeat(6)}<colorinfo>`);
    lines.push(`${"\t".repeat(7)}<lut></lut>`);
    lines.push(`${"\t".repeat(7)}<lut1></lut1>`);
    lines.push(`${"\t".repeat(7)}<asc_sop></asc_sop>`);
    lines.push(`${"\t".repeat(7)}<asc_sat></asc_sat>`);
    lines.push(`${"\t".repeat(7)}<lut2></lut2>`);
    lines.push(`${"\t".repeat(6)}</colorinfo>`);
    if (clipExtras?.labelsRaw) {
      lines.push(`${"\t".repeat(6)}${clipExtras.labelsRaw.trim()}`);
    }
    lines.push(`${"\t".repeat(5)}</clipitem>`);
    return lines;
  }

  renderVideoTrack(trackPlan, context, state, referenceTemplate = null) {
    const track = trackPlan.track;
    const lines = [];
    lines.push(
      `${"\t".repeat(4)}<track TL.SQTrackShy="${getTrackShy(
        track
      )}" TL.SQTrackExpandedHeight="${getTrackExpandedHeight(
        track
      )}" TL.SQTrackExpanded="${getTrackExpanded(track)}" MZ.TrackTargeted="${track.targeted ? 1 : 0}">`
    );
    for (const entry of trackPlan.entries) {
      lines.push(...this.renderClipItem(entry, context, state, referenceTemplate));
    }
    lines.push(`${"\t".repeat(5)}<enabled>${track.muted ? "FALSE" : "TRUE"}</enabled>`);
    lines.push(`${"\t".repeat(5)}<locked>${track.locked ? "TRUE" : "FALSE"}</locked>`);
    lines.push(`${"\t".repeat(4)}</track>`);
    return lines.join("\n");
  }

  renderAudioTrack(trackPlan, context, state, referenceTemplate = null) {
    const track = trackPlan.track;
    const referenceTrackTemplate =
      referenceTemplate?.audioTrackTemplates[(track.exportIndex - 1) % (referenceTemplate.audioTrackTemplates.length || 1)];
    const attrs = referenceTrackTemplate
      ? referenceTrackTemplate.attrs.trim()
      : [
          `TL.SQTrackAudioKeyframeStyle="${Number.isFinite(track.audioKeyframeStyle) ? track.audioKeyframeStyle : 0}"`,
          `TL.SQTrackShy="${getTrackShy(track)}"`,
          `TL.SQTrackExpandedHeight="${getTrackExpandedHeight(track)}"`,
          `TL.SQTrackExpanded="${getTrackExpanded(track)}"`,
          `MZ.TrackTargeted="${track.targeted ? 1 : 0}"`,
          `PannerCurrentValue="${xmlEscape(track.pannerCurrentValue || "0.5")}"`,
          `PannerIsInverted="${xmlEscape(track.pannerIsInverted || "true")}"`,
          `PannerStartKeyframe="${xmlEscape(track.pannerStartKeyframe || getDefaultPannerStartKeyframe())}"`,
          `PannerName="平衡"`,
          `currentExplodedTrackIndex="${xmlEscape(track.currentExplodedTrackIndex || "0")}"`,
          `totalExplodedTrackCount="${xmlEscape(track.totalExplodedTrackCount || "1")}"`,
          `premiereTrackType="${getPremiereTrackType(track)}"`,
        ].join(" ");
    const attrText = attrs ? ` ${attrs}` : "";

    const lines = [];
    lines.push(`${"\t".repeat(4)}<track${attrText}>`);
    for (const entry of trackPlan.entries) {
      lines.push(...this.renderClipItem(entry, context, state, referenceTemplate));
    }
    lines.push(`${"\t".repeat(5)}<enabled>${track.muted ? "FALSE" : "TRUE"}</enabled>`);
    lines.push(`${"\t".repeat(5)}<locked>${track.locked ? "TRUE" : "FALSE"}</locked>`);
    lines.push(
      `${"\t".repeat(5)}<outputchannelindex>${
        referenceTrackTemplate?.outputchannelindex || ((track.exportIndex - 1) % 2) + 1
      }</outputchannelindex>`
    );
    lines.push(`${"\t".repeat(4)}</track>`);
    return lines.join("\n");
  }

  exportSequenceToXmeml(sequenceUid, outputPath, exportOptions = {}) {
    const plan = this.buildExportPlan(sequenceUid, exportOptions);
    const { context } = plan;
    const referenceTemplate = this.getReferenceTemplate(exportOptions.templateXmlPath);
    const masterClipIdByUid = new Map();
    const fileIdByKey = new Map();
    const state = {
      fileBlockRendered: new Set(),
      getMasterClipId(masterClipUid) {
        if (!masterClipIdByUid.has(masterClipUid)) {
          masterClipIdByUid.set(masterClipUid, `masterclip-${masterClipIdByUid.size + 1}`);
        }
        return masterClipIdByUid.get(masterClipUid);
      },
      getFileId(fileKey) {
        if (!fileIdByKey.has(fileKey)) {
          fileIdByKey.set(fileKey, `file-${fileIdByKey.size + 1}`);
        }
        return fileIdByKey.get(fileKey);
      },
    };

    const renderedVideoTracks = plan.videoTracks.map((trackPlan) =>
      this.renderVideoTrack(trackPlan, context, state, referenceTemplate)
    );
    const renderedAudioTracks = plan.audioTracks.map((trackPlan) =>
      this.renderAudioTrack(trackPlan, context, state, referenceTemplate)
    );

    const durationTicks = plan.sequenceDurationTicks;
    const lines = [
      `<?xml version="1.0" encoding="UTF-8"?>`,
      `<!DOCTYPE xmeml>`,
      `<xmeml version="4">`,
      `\t<sequence id="sequence-1" TL.SQAudioVisibleBase="0" TL.SQVideoVisibleBase="0" TL.SQVisibleBaseTime="0" TL.SQAVDividerPosition="0.5" TL.SQHideShyTracks="0" TL.SQHeaderWidth="236" TL.SQDataTrackViewControlState="0" Monitor.ProgramZoomOut="${durationTicks}" Monitor.ProgramZoomIn="0" TL.SQTimePerPixel="3.3093467336683418" AM.TrackVScrollPosition="0" AM.TrackScrollPosition="0" MZ.EditLine="${durationTicks}" MZ.Sequence.PreviewFrameSizeHeight="${context.frameRect.height}" MZ.Sequence.PreviewFrameSizeWidth="${context.frameRect.width}" MZ.Sequence.AudioTimeDisplayFormat="200" MZ.Sequence.PreviewRenderingClassID="1061109567" MZ.Sequence.PreviewRenderingPresetCodec="1634755439" MZ.Sequence.PreviewRenderingPresetPath="EncoderPresets/SequencePreview/795454d9-d3c2-429d-9474-923ab13b7018/QuickTime.epr" MZ.Sequence.PreviewUseMaxRenderQuality="false" MZ.Sequence.PreviewUseMaxBitDepth="false" MZ.Sequence.EditingModeGUID="795454d9-d3c2-429d-9474-923ab13b7018" MZ.Sequence.VideoTimeDisplayFormat="101" MZ.WorkOutPoint="${durationTicks}" MZ.WorkInPoint="0" explodedTracks="true">`,
      `\t\t<uuid>${sequenceUid}</uuid>`,
      `\t\t<duration>${plan.sequenceDurationFrames}</duration>`,
      `\t\t<rate>`,
      `\t\t\t<timebase>${context.sequenceFps}</timebase>`,
      `\t\t\t<ntsc>FALSE</ntsc>`,
      `\t\t</rate>`,
      `\t\t<name>${xmlEscape(context.sequenceName)}</name>`,
      `\t\t<media>`,
      `\t\t\t<video>`,
      `\t\t\t\t<format>`,
      `\t\t\t\t\t<samplecharacteristics>`,
      `\t\t\t\t\t\t<rate>`,
      `\t\t\t\t\t\t\t<timebase>${context.sequenceFps}</timebase>`,
      `\t\t\t\t\t\t\t<ntsc>FALSE</ntsc>`,
      `\t\t\t\t\t\t</rate>`,
      `\t\t\t\t\t\t<codec>`,
      `\t\t\t\t\t\t\t<name>Apple ProRes 422</name>`,
      `\t\t\t\t\t\t</codec>`,
      `\t\t\t\t\t\t<width>${context.frameRect.width}</width>`,
      `\t\t\t\t\t\t<height>${context.frameRect.height}</height>`,
      `\t\t\t\t\t\t<anamorphic>FALSE</anamorphic>`,
      `\t\t\t\t\t\t<pixelaspectratio>square</pixelaspectratio>`,
      `\t\t\t\t\t\t<fielddominance>none</fielddominance>`,
      `\t\t\t\t\t\t<colordepth>24</colordepth>`,
      `\t\t\t\t\t</samplecharacteristics>`,
      `\t\t\t\t</format>`,
      renderedVideoTracks.join("\n"),
      `\t\t\t</video>`,
      `\t\t\t<audio>`,
      `\t\t\t\t<numOutputChannels>${
        referenceTemplate?.audioNumOutputChannels || Math.max(context.audioOutputChannels || 2, 1)
      }</numOutputChannels>`,
      `\t\t\t\t<format>`,
      `\t\t\t\t\t<samplecharacteristics>`,
      `\t\t\t\t\t\t<depth>16</depth>`,
      `\t\t\t\t\t\t<samplerate>${context.audioSampleRate || 48000}</samplerate>`,
      `\t\t\t\t\t</samplecharacteristics>`,
      `\t\t\t\t</format>`,
      referenceTemplate?.audioOutputsBlock ? `\t\t\t\t${referenceTemplate.audioOutputsBlock}` : renderAudioOutputs(context.audioOutputChannels || 2),
      renderedAudioTracks.join("\n"),
      `\t\t\t</audio>`,
      `\t\t</media>`,
      `\t</sequence>`,
      `</xmeml>`,
      ``,
    ];

    ensureDir(path.dirname(outputPath));
    fs.writeFileSync(outputPath, lines.join("\n"), "utf8");

    return {
      outputPath,
      sequenceName: context.sequenceName,
      durationFrames: plan.sequenceDurationFrames,
      videoTracks: plan.videoTracks.length,
      audioTracks: plan.audioTracks.length,
      sourceVideoTracks: context.videoTracks.length,
      sourceAudioTracks: context.audioTracks.length,
      exportedVideoClipItems: plan.videoTracks.reduce((total, trackPlan) => total + trackPlan.entries.length, 0),
      exportedAudioClipItems: plan.audioTracks.reduce((total, trackPlan) => total + trackPlan.entries.length, 0),
      skipped: plan.skipped,
      options: plan.options,
    };
  }

  collectSequenceMedia(sequenceUid, { includeNested = true } = {}) {
    const visitedSequences = new Set();
    const mediaByPath = new Map();

    const walk = (uid) => {
      if (visitedSequences.has(uid)) {
        return;
      }
      visitedSequences.add(uid);
      const context = this.getSequenceContext(uid);
      const allTrackItemRefs = [
        ...context.videoTracks.flatMap((track) => track.itemRefs),
        ...context.audioTracks.flatMap((track) => track.itemRefs),
      ];
      for (const trackItemRef of allTrackItemRefs) {
        const trackItemBlock =
          this.maps.videoTrackItems.get(trackItemRef) ||
          this.maps.audioTrackItems.get(trackItemRef);
        if (!trackItemBlock) {
          continue;
        }
        const parsedTrackItem = parseTrackItemBlock(trackItemBlock);
        const subClipBlock = this.maps.subClips.get(parsedTrackItem.subClipRef);
        if (!subClipBlock) {
          continue;
        }
        const subClip = parseSubClipBlock(subClipBlock);
        const mediaMeta = this.resolveMediaMeta(subClip, context);
        if (mediaMeta.kind === "sequence" && mediaMeta.nestedSequenceUid) {
          if (includeNested) {
            walk(mediaMeta.nestedSequenceUid);
          }
          continue;
        }
        if (mediaMeta.path && !mediaByPath.has(mediaMeta.path)) {
          mediaByPath.set(mediaMeta.path, {
            path: mediaMeta.path,
            name: mediaMeta.title || path.basename(mediaMeta.path),
            masterClipName: mediaMeta.masterClipName,
          });
        }
      }
    };

    walk(sequenceUid);
    return Array.from(mediaByPath.values()).sort((a, b) => a.path.localeCompare(b.path, "zh-Hans-CN"));
  }

  buildSequenceMediaManifest(sequenceUid, { includeNested = true } = {}) {
    const sequenceContext = this.getSequenceContext(sequenceUid);
    const mediaList = this.collectSequenceMedia(sequenceUid, { includeNested });
    const items = mediaList.map((item, index) => {
      const sourcePath = item.path;
      const missing = !sourcePath || !fs.existsSync(sourcePath);
      const sizeBytes = missing ? null : safeStatSize(sourcePath);
      const filteredRename = false;
      const selected = !missing;
      return {
        id: `media-${index + 1}`,
        name: item.name || path.basename(sourcePath || ""),
        path: sourcePath,
        sizeBytes,
        missing,
        filteredRename,
        selected,
        status: getManifestItemStatus({ missing, filteredRename, selected }),
      };
    });

    return {
      projectPath: this.projectPath,
      sequenceUid,
      sequenceName: sequenceContext.sequenceName,
      includeNested,
      totals: {
        discovered: items.length,
        selected: items.filter((item) => item.selected).length,
        missing: items.filter((item) => item.missing).length,
        filtered: items.filter((item) => item.filteredRename).length,
        totalSizeBytes: items.reduce((sum, item) => sum + (Number.isFinite(item.sizeBytes) ? item.sizeBytes : 0), 0),
        selectedSizeBytes: items.reduce(
          (sum, item) => sum + (item.selected && Number.isFinite(item.sizeBytes) ? item.sizeBytes : 0),
          0,
        ),
      },
      items,
    };
  }

  collectProjectMedia() {
    const mediaByPath = new Map();
    for (const mediaBlock of this.maps.media.values()) {
      const parsed = parseMediaBlock(mediaBlock);
      if (!parsed.filePath || parsed.infinite) {
        continue;
      }
      if (!mediaByPath.has(parsed.filePath)) {
        mediaByPath.set(parsed.filePath, {
          path: parsed.filePath,
          name: parsed.title || path.basename(parsed.filePath),
        });
      }
    }
    return Array.from(mediaByPath.values()).sort((a, b) => a.path.localeCompare(b.path, "zh-Hans-CN"));
  }

  copyMediaFromManifest({
    destinationDir,
    manifest,
    preserveStructure = true,
    overwrite = false,
  }) {
    if (!manifest || !Array.isArray(manifest.items)) {
      throw new Error("manifest 无效，缺少 items 列表");
    }
    ensureDir(destinationDir);

    const copied = [];
    const skipped = [];
    const missing = [];
    const filtered = [];
    const errors = [];
    const selectedItems = [];

    for (const rawItem of manifest.items) {
      const item = {
        id: rawItem.id || "",
        name: rawItem.name || path.basename(rawItem.path || ""),
        path: rawItem.path || "",
        missing: Boolean(rawItem.missing),
        filteredRename: Boolean(rawItem.filteredRename),
        selected: Boolean(rawItem.selected) && !Boolean(rawItem.missing),
      };
      item.status = getManifestItemStatus(item);
      const sourcePath = item.path;
      const targetPath = destinationPathForSource(destinationDir, sourcePath, preserveStructure);

      if (item.filteredRename) {
        filtered.push({ sourcePath, targetPath, name: item.name, reason: "rename_folder" });
        continue;
      }

      if (item.missing || !sourcePath || !fs.existsSync(sourcePath)) {
        missing.push({ sourcePath, targetPath, name: item.name });
        continue;
      }

      if (!item.selected) {
        continue;
      }
      selectedItems.push(item);
      ensureDir(path.dirname(targetPath));

      if (fs.existsSync(targetPath) && !overwrite) {
        skipped.push({ sourcePath, targetPath, reason: "exists" });
        continue;
      }

      try {
        fs.copyFileSync(sourcePath, targetPath);
        copied.push({ sourcePath, targetPath, name: item.name });
      } catch (error) {
        errors.push({ sourcePath, targetPath, error: error.message });
      }
    }

    const report = {
      projectPath: this.projectPath,
      sequenceUid: manifest.sequenceUid || null,
      sequenceName: manifest.sequenceName || "",
      includeNested: Boolean(manifest.includeNested),
      destinationDir,
      preserveStructure,
      overwrite,
      totals: {
        discovered: manifest.items.length,
        selected: selectedItems.length,
        copied: copied.length,
        skipped: skipped.length,
        missing: missing.length,
        filtered: filtered.length,
        errors: errors.length,
      },
      copied,
      skipped,
      missing,
      filtered,
      errors,
    };

    const reportPath = path.join(destinationDir, "media_copy_report.json");
    fs.writeFileSync(reportPath, JSON.stringify(report, null, 2), "utf8");
    return { ...report, reportPath };
  }
}

function parseArgs(argv) {
  const [command, ...rest] = argv;
  const options = {};
  for (let i = 0; i < rest.length; i += 1) {
    const token = rest[i];
    if (!token.startsWith("--")) {
      continue;
    }
    const key = token.slice(2);
    const next = rest[i + 1];
    if (!next || next.startsWith("--")) {
      options[key] = true;
      continue;
    }
    options[key] = next;
    i += 1;
  }
  return { command, options };
}

function required(options, key) {
  if (!options[key]) {
    throw new Error(`缺少参数 --${key}`);
  }
  return options[key];
}

function parseBool(value, fallback) {
  if (value === undefined) {
    return fallback;
  }
  if (typeof value === "boolean") {
    return value;
  }
  return ["1", "true", "yes", "y", "on"].includes(String(value).toLowerCase());
}

function summarizeCopyResult(result) {
  return {
    projectPath: result.projectPath,
    sequenceUid: result.sequenceUid,
    sequenceName: result.sequenceName,
    includeNested: result.includeNested,
    destinationDir: result.destinationDir,
    preserveStructure: result.preserveStructure,
    overwrite: result.overwrite,
    totals: result.totals,
    reportPath: result.reportPath,
  };
}

function parseManifestOptions(options) {
  if (options["manifest-path"]) {
    return JSON.parse(fs.readFileSync(options["manifest-path"], "utf8"));
  }
  if (options.manifest) {
    return JSON.parse(options.manifest);
  }
  throw new Error("缺少参数 --manifest-path 或 --manifest");
}

function main() {
  try {
    const { command, options } = parseArgs(process.argv.slice(2));
    if (!command) {
      throw new Error("缺少命令: list-sequences | scan-media | copy-media");
    }
    const projectPath = required(options, "project");
    const tool = new PremiereProjectTool(projectPath);

    if (command === "list-sequences") {
      ok({
        projectPath,
        sequences: tool.listSequences(),
      });
      return;
    }

    if (command === "scan-media") {
      const sequenceUid = required(options, "sequence-uid");
      ok(tool.buildSequenceMediaManifest(sequenceUid, { includeNested: parseBool(options["include-nested"], true) }));
      return;
    }

    if (command === "copy-media") {
      const destinationDir = required(options, "destination");
      const manifest = parseManifestOptions(options);
      const result = tool.copyMediaFromManifest({
        destinationDir,
        manifest,
        preserveStructure: parseBool(options["preserve-structure"], true),
        overwrite: parseBool(options.overwrite, false),
      });
      ok(parseBool(options["summary-only"], false) ? summarizeCopyResult(result) : result);
      return;
    }

    throw new Error(`未知命令: ${command}`);
  } catch (error) {
    fail(error.message, error.stack);
  }
}

module.exports = {
  ADJUSTMENT_LAYER_RE,
  DEFAULT_XML_OPTIONS,
  PremiereProjectTool,
  containsRenameFolder,
  parseBool,
};

if (require.main === module) {
  main();
}
