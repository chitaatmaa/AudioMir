#include <algorithm>
#include <cmath>
#include <vector>

#include "signalsmith-stretch.h"

#ifdef _WIN32
#define SS_API extern "C" __declspec(dllexport)
#else
#define SS_API extern "C" __attribute__((visibility("default")))
#endif

namespace {

struct StreamCtx {
    signalsmith::stretch::SignalsmithStretch<float> stretch;
    int channels = 2;
    int sample_rate = 44100;
    float semitones = 0.0f;
    double out_accum = 0.0;
    int preroll_left = 0;
    bool started = false;

    std::vector<std::vector<float>> in_ch;
    std::vector<std::vector<float>> out_ch;
    std::vector<float*> in_ptrs;
    std::vector<float*> out_ptrs;

    void init(int ch, int sr) {
        channels = std::max(1, std::min(8, ch));
        sample_rate = std::max(8000, sr);
        stretch.presetDefault(channels, static_cast<float>(sample_rate));
        in_ch.resize(channels);
        out_ch.resize(channels);
        in_ptrs.resize(channels);
        out_ptrs.resize(channels);
        reset();
    }

    void reset() {
        stretch.reset();
        if (std::abs(semitones) >= 1e-5f) {
            stretch.setTransposeSemitones(semitones, 8000.0f / static_cast<float>(sample_rate));
        }
        out_accum = 0.0;
        preroll_left = 0;
        started = false;
    }

    void prepare_io(int n_in, int n_out) {
        for (int c = 0; c < channels; ++c) {
            if (static_cast<int>(in_ch[c].size()) < n_in) {
                in_ch[c].resize(n_in);
            }
            if (static_cast<int>(out_ch[c].size()) < n_out) {
                out_ch[c].resize(n_out);
            }
            in_ptrs[c] = in_ch[c].data();
            out_ptrs[c] = out_ch[c].data();
        }
    }
};

inline float clamp_sample(float v) {
    return v < -1.0f ? -1.0f : (v > 1.0f ? 1.0f : v);
}

}  // namespace

SS_API void* ss_create(int channels, int sample_rate) {
    auto* ctx = new StreamCtx();
    ctx->init(channels, sample_rate);
    return ctx;
}

SS_API void ss_destroy(void* handle) {
    delete static_cast<StreamCtx*>(handle);
}

SS_API void ss_reset(void* handle) {
    if (!handle) return;
    static_cast<StreamCtx*>(handle)->reset();
}

SS_API void ss_set_transpose(void* handle, float semitones) {
    if (!handle) return;
    auto* ctx = static_cast<StreamCtx*>(handle);
    ctx->semitones = std::max(-24.0f, std::min(24.0f, semitones));
    ctx->stretch.setTransposeSemitones(ctx->semitones, 8000.0f / static_cast<float>(ctx->sample_rate));
}

SS_API int ss_process(
    void* handle,
    const float* in_interleaved,
    int in_frames,
    float speed,
    float* out_interleaved,
    int max_out_frames
) {
    if (!handle || !in_interleaved || !out_interleaved || in_frames <= 0 || max_out_frames <= 0) {
        return 0;
    }
    auto* ctx = static_cast<StreamCtx*>(handle);
    double spd = std::max(0.25, std::min(4.0, static_cast<double>(speed)));

    if (!ctx->started) {
        ctx->started = true;
        ctx->preroll_left = ctx->stretch.outputLatency() +
            static_cast<int>(std::llround(static_cast<double>(ctx->stretch.inputLatency()) / spd));
    }

    double exact_out = static_cast<double>(in_frames) / spd + ctx->out_accum;
    int total_out = static_cast<int>(std::llround(exact_out));
    if (total_out < 0) total_out = 0;
    ctx->out_accum = exact_out - static_cast<double>(total_out);

    if (total_out == 0) {
        return 0;
    }

    ctx->prepare_io(in_frames, total_out);
    const int ch = ctx->channels;
    for (int i = 0; i < in_frames; ++i) {
        const float* frame = in_interleaved + i * ch;
        for (int c = 0; c < ch; ++c) {
            ctx->in_ch[c][i] = frame[c];
        }
    }

    ctx->stretch.process(ctx->in_ptrs.data(), in_frames, ctx->out_ptrs.data(), total_out);

    int skip = std::min(ctx->preroll_left, total_out);
    ctx->preroll_left -= skip;

    int emit = std::min(total_out - skip, max_out_frames);
    for (int i = 0; i < emit; ++i) {
        float* frame = out_interleaved + i * ch;
        for (int c = 0; c < ch; ++c) {
            frame[c] = clamp_sample(ctx->out_ch[c][skip + i]);
        }
    }
    return emit;
}

SS_API int ss_flush(
    void* handle,
    float speed,
    float* out_interleaved,
    int max_out_frames
) {
    if (!handle || !out_interleaved || max_out_frames <= 0) {
        return 0;
    }
    auto* ctx = static_cast<StreamCtx*>(handle);
    if (!ctx->started) {
        return 0;
    }
    double spd = std::max(0.25, std::min(4.0, static_cast<double>(speed)));
    int pad_in = ctx->stretch.inputLatency() + ctx->stretch.outputLatency();
    double exact_out = static_cast<double>(pad_in) / spd + ctx->out_accum;
    int total_out = std::max(1, static_cast<int>(std::llround(exact_out)));

    ctx->prepare_io(pad_in, total_out);
    const int ch = ctx->channels;
    for (int c = 0; c < ch; ++c) {
        std::fill(ctx->in_ch[c].begin(), ctx->in_ch[c].begin() + pad_in, 0.0f);
    }

    ctx->stretch.process(ctx->in_ptrs.data(), pad_in, ctx->out_ptrs.data(), total_out);

    int skip = std::min(ctx->preroll_left, total_out);
    int emit = std::min(total_out - skip, max_out_frames);
    for (int i = 0; i < emit; ++i) {
        float* frame = out_interleaved + i * ch;
        for (int c = 0; c < ch; ++c) {
            frame[c] = clamp_sample(ctx->out_ch[c][skip + i]);
        }
    }
    ctx->reset();
    return emit;
}