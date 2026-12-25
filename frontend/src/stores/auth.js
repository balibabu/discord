import { create } from 'zustand'
import { api, redirectToLogin, SESSION_ENDED_NOTICE } from '../lib/api'
import { getDeviceId } from '../lib/device'

const LOGGED_OUT_EVERYWHERE_NOTICE = 'You have been logged out of all devices.'
const deviceConfig = () => ({ headers: { 'X-Device-Id': getDeviceId() } })
let logoutEverywhere = false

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
    if (data.token) localStorage.setItem('token', data.token)
  },

  logoutAllDevices: async () => {
    logoutEverywhere = true
    try {
      await api.post('/auth/logout-all/')
    } catch (err) {
      logoutEverywhere = false
      throw err
    }
    redirectToLogin(LOGGED_OUT_EVERYWHERE_NOTICE)
  },

  logout: () => {
    localStorage.removeItem('token')
    set({ user: null })
  },

  expire: () => redirectToLogin(logoutEverywhere ? LOGGED_OUT_EVERYWHERE_NOTICE : SESSION_ENDED_NOTICE),
}))
