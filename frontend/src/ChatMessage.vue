<script setup lang="ts">
import { computed } from 'vue'
import type { Message } from './api'
import { renderMarkdown } from './markdown'

const props = defineProps<{ message: Message }>()
const html = computed(() => props.message.role === 'assistant' ? renderMarkdown(props.message.content) : '')
</script>

<template>
  <article :class="['message', message.role]">
    <h2 class="message-author">{{ message.role === 'user' ? '你' : 'AstraOps' }}</h2>
    <p v-if="message.role === 'user'" class="message-text">{{ message.content }}</p>
    <div v-else class="markdown" v-html="html"></div>
  </article>
</template>
