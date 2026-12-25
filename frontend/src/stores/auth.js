import { create } from 'zustand'
import { api } from '../lib/api'
import { getDeviceId } from '../lib/device'

const deviceConfig = () => ({ headers: { 'X-Device-Id': getDeviceId() } })

function storeRotatedToken(data) {
  if (data?.token) localStorage.setItem('token', data.token)
}

export const useAuth = create((set) => ({
  user: null,
  ready: false,
  signupEnabled: null,

  loadSignupEnabled: async () => {
    try {
      const { data } = await api.get('/auth/register/')
      set({ signupEnabled: !!data.signup_enabled })
    } catch {
      set({ signupEnabled: false })
    }
  },

  init: async () => {
    if (!localStorage.getItem('token')) {
      set({ ready: true })
      return
    }
    try {
      const { data } = await api.get('/auth/me/')
      set({ user: data, ready: true })
    } catch {
      localStorage.removeItem('token')
      set({ ready: true })
    }
  },

  authenticate: async (endpoint, username, password) => {
    const { data } = await api.post(`/auth/${endpoint}/`, { username, password })
    localStorage.setItem('token', data.token)
    set({ user: data.user })
    return data.user
  },

  setUser: (user) => set({ user }),

  updateMe: async (payload) => {
    const { data } = await api.patch('/auth/me/', payload)
    set({ user: data })
    return data
  },

  changePassword: async (currentPassword, newPassword) => {
    const { data } = await api.post(
      '/auth/password/',
      { current_password: currentPassword, new_password: newPassword },
      deviceConfig(),
    )
    storeRotatedToken(data)
  },

  logoutAllDevices: async (password) => {
    const { data } = await api.post('/auth/logout-all/', { password }, deviceConfig())
    storeRotatedToken(data)
  },

  logout: () => {
    localStorage.removeItem('token')
    set({ user: null })
  },

  expire: () => {
    localStorage.removeItem('token')
    sessionStorage.setItem('sessionExpired', '1')
    if (window.location.pathname !== '/login') window.location.href = '/login'
  },
}))
