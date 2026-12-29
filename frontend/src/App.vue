<script setup>
import { onMounted } from 'vue'
import { useRoute } from 'vue-router'
import { useUiStore } from './stores/ui'
import AppShell from './layouts/AppShell.vue'
import ToastHost from './components/ToastHost.vue'

const route = useRoute()
const ui = useUiStore()
onMounted(() => ui.init())
</script>

<template>
  <router-view v-if="route.meta.bare" />
  <AppShell v-else />
  <ToastHost />
</template>
