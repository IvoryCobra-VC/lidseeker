package com.lidseeker.app.ui.requests

import com.lidseeker.app.data.MusicRequest

/** One row of the Requests list: a lone request, or a batch under one header. */
sealed interface RequestEntry {
    val key: String

    data class Single(val req: MusicRequest) : RequestEntry {
        override val key get() = "r${req.id}"
    }

    data class Batch(
        val batchId: Int,
        val label: String,          // "Artist: Some Artist"
        val ready: Int,
        val total: Int,
        val items: List<MusicRequest>,
    ) : RequestEntry {
        override val key get() = "b$batchId"
    }
}

/** "Artist: X" / "Playlist: Y" for a batch header. */
fun batchLabel(kind: String?, title: String?): String {
    val k = when (kind) {
        "artist" -> "Artist"
        "playlist" -> "Playlist"
        else -> "Batch"
    }
    return "$k: ${title?.takeIf { it.isNotBlank() } ?: "Untitled"}"
}

/**
 * Collapse rows sharing a batchId into one entry placed where its newest row was
 * (the list is newest-first). Ready/total come from the server (they include
 * cleared rows), falling back to counting the visible rows.
 */
fun groupRequests(items: List<MusicRequest>): List<RequestEntry> {
    val order = mutableListOf<Any>()                     // MusicRequest or batch id
    val batches = linkedMapOf<Int, MutableList<MusicRequest>>()
    for (req in items) {
        val id = req.batchId
        if (id == null) {
            order += req
        } else {
            batches.getOrPut(id) { order += id; mutableListOf() } += req
        }
    }
    return order.map { o ->
        if (o is MusicRequest) {
            RequestEntry.Single(o)
        } else {
            val rows = batches.getValue(o as Int)
            val first = rows.first()
            RequestEntry.Batch(
                batchId = o,
                label = batchLabel(first.batchKind, first.batchTitle),
                ready = first.batchReady ?: rows.count { it.status == "available" },
                total = first.batchTotal ?: rows.size,
                items = rows,
            )
        }
    }
}
