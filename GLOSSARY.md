# Codex Voice Bridge

The audio path between a Mac and a native Codex voice session on Linux.

## Language

**Audio bridge**  
An explicitly enabled connection between the Mac and the PulseAudio devices used by Codex.

**Microphone channel**  
The part of the **audio bridge** that sends Mac microphone audio to Codex.

**Return audio channel**  
The optional part of the **audio bridge** that carries Codex playback to the Mac.

**Duplex mode**  
An **audio bridge** with both the **microphone channel** and **return audio channel** enabled.

**Signal**  
An audio level above the detection threshold in PCM already flowing through a channel.
