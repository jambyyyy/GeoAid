import { View, StyleSheet, KeyboardAvoidingView, Platform } from "react-native";

function MobileShell({ children }) {
  return (
    <View style={styles.shell}>
      <KeyboardAvoidingView
        style={styles.keyboardView}
        behavior={Platform.OS === "ios" ? "padding" : "height"}
        keyboardVerticalOffset={0}
      >
        <View style={styles.content}>{children}</View>
      </KeyboardAvoidingView>
    </View>
  );
}

const styles = StyleSheet.create({
  shell: {
    flex: 1,
    width: "100%",
    backgroundColor: "#f5f7fa",
  },

  keyboardView: {
    flex: 1,
    width: "100%",
  },

  content: {
    flex: 1,
    width: "100%",
  },
});

export default MobileShell;
